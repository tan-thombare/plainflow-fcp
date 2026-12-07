"""Deterministic calculator tests for FX, consolidation, eliminations, and statements."""

from __future__ import annotations

import csv
import json
import shutil
import uuid
from collections.abc import Iterator
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

import pytest

from src.consolidate import consolidate, filter_stage_a_approved_journals
from src.fx import FXResolver
from src.ingest import ingest_all
from src.models import ConsolidationResult, Issue
from src.statements import write_all_outputs
from src.validate import run_inspector

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"


@pytest.fixture(scope="module")
def consolidation_bundle() -> tuple[ConsolidationResult, list[Issue]]:
    data, ingest_issues = ingest_all(DATA_DIR)
    assert ingest_issues == []
    issues = run_inspector(data)
    approved = filter_stage_a_approved_journals(data, issues)
    result = consolidate(data, approved, issues)
    return result, issues


@pytest.fixture(scope="module")
def written_outputs(
    consolidation_bundle: tuple[ConsolidationResult, list[Issue]],
) -> Iterator[dict[str, Path]]:
    result, _ = consolidation_bundle
    out_dir = ROOT_DIR / f".tmp_calc_out_{uuid.uuid4().hex[:8]}"
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        yield write_all_outputs(result, out_dir)
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


def test_fx_resolver_direct_cross_and_missing_rates() -> None:
    data, _ = ingest_all(DATA_DIR)
    fx = FXResolver(data.fx_rates)

    # Direct lookup
    assert fx.get_rate("GBP", "USD", "closing") == Decimal("1.2530")
    assert fx.get_rate("GBP", "USD", "average") == Decimal("1.2780")
    assert fx.get_rate("USD", "INR", "closing") == Decimal("85.62")

    # Cross-rate lookup: exact same rate_type product at full precision
    assert fx.get_rate("GBP", "INR", "closing") == Decimal("1.2530") * Decimal("85.62")
    assert fx.get_rate("GBP", "INR", "h2_average") == Decimal("1.2840") * Decimal("83.95")

    # Missing GBP/SGD closing rate must return None (never fall back to opening/average)
    assert fx.get_rate("GBP", "SGD", "closing") is None
    assert fx.to_gbp(Decimal("40000.00"), "SGD", "closing") is None

    # GBP passthrough & float rejection
    assert fx.to_gbp(Decimal("100.00"), "GBP", "closing") == Decimal("100.00")
    with pytest.raises(TypeError, match="float is not allowed"):
        fx.to_gbp(100.0, "USD", "closing")  # type: ignore[arg-type]


def test_accounting_invariants(
    consolidation_bundle: tuple[ConsolidationResult, list[Issue]],
    written_outputs: dict[str, Path],
) -> None:
    result, _ = consolidation_bundle

    # Unrounded consolidated TB known balances + excluded carrying amounts must sum to 0.00
    unrounded_known_tb_sum = sum((row.known_balance_gbp for row in result.consolidated_tb), Decimal("0"))
    assert abs(unrounded_known_tb_sum + result.excluded_carrying_gbp) < Decimal("1e-18")

    # Serialized consolidated_tb.csv known_balance_gbp + excluded_carrying_gbp must sum to 0.00 within 0.02 GBP
    with written_outputs["consolidated_tb"].open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    csv_known_sum = sum((Decimal(r["known_balance_gbp"]) for r in rows), Decimal("0"))
    assert abs(csv_known_sum + result.excluded_carrying_gbp) <= Decimal("0.02"), (
        f"Consolidated TB CSV sum was {csv_known_sum} + {result.excluded_carrying_gbp}"
    )
    cash_row = next(r for r in rows if r["account_code"] == "1100")
    assert cash_row["balance_gbp"] == "null"
    assert Decimal(cash_row["known_balance_gbp"]) == Decimal("7787215.90")

    # Balance Sheet dual-field identity: total_assets/total_equity are null when FX is missing,
    # and known_total_assets + excluded_carrying_gbp == known_total_liabilities + known_total_equity
    bs_data = json.loads(written_outputs["balance_sheet"].read_text(encoding="utf-8"))
    assert bs_data["total_assets"] is None
    assert bs_data["total_equity"] is None
    assert bs_data["total_liabilities_and_equity"] is None
    known_assets = Decimal(bs_data["known_total_assets"])
    known_liabilities = Decimal(bs_data["known_total_liabilities"])
    known_equity = Decimal(bs_data["known_total_equity"])
    excluded_carrying = Decimal(bs_data["excluded_carrying_gbp"])
    assert known_assets == Decimal("28552262.95")
    assert excluded_carrying == Decimal("23010.00")
    assert abs((known_assets + excluded_carrying) - (known_liabilities + known_equity)) <= Decimal("0.02")

    # P&L identity: group_profit == profit_owners + profit_nci (within rounding tolerance)
    pl_data = json.loads(written_outputs["profit_and_loss"].read_text(encoding="utf-8"))
    assert abs(
        Decimal(pl_data["group_profit"]) - (Decimal(pl_data["profit_owners"]) + Decimal(pl_data["profit_nci"]))
    ) <= Decimal("0.02")


def test_independent_recomputations_and_eliminations(
    consolidation_bundle: tuple[ConsolidationResult, list[Issue]],
    written_outputs: dict[str, Path],
) -> None:
    result, issues = consolidation_bundle

    # 1. Goodwill independent recomputation:
    # 147,600,000 INR / (1.253 * 85.62) rounded HALF_UP to 2dp
    expected_goodwill = (
        Decimal("147600000") / (Decimal("1.253") * Decimal("85.62"))
    ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    ctrl = json.loads(written_outputs["control_figures"].read_text(encoding="utf-8"))
    assert Decimal(ctrl["goodwill_closing"]) == expected_goodwill

    # 2. Intercompany BS (1250, 2150) and P&L (4200, 6300) net to 0.00 after elimination
    with written_outputs["consolidated_tb"].open("r", encoding="utf-8", newline="") as handle:
        tb_by_code = {r["account_code"]: Decimal(r["known_balance_gbp"]) for r in csv.DictReader(handle)}
    assert tb_by_code["1250"] == Decimal("0.00")
    assert tb_by_code["2150"] == Decimal("0.00")
    assert tb_by_code["4200"] == Decimal("0.00")
    assert tb_by_code["6300"] == Decimal("0.00")
    assert tb_by_code["1600"] == Decimal("0.00")
    assert tb_by_code["1610"] == Decimal("0.00")

    # 3. SGD bank balance is null (carrying amount excluded, never assumed)
    assert ctrl["total_assets"] is None
    assert ctrl["total_equity"] is None
    assert ctrl["sgd_bank_gbp"]["value"] is None
    assert isinstance(ctrl["sgd_bank_gbp"]["reason"], str)
    assert "GBP/SGD" in ctrl["sgd_bank_gbp"]["reason"]
    assert ctrl["sgd_bank_gbp"]["excluded_carrying_gbp"] == "23010.00"
    assert ctrl["sgd_bank_gbp"]["known_total_assets"] == "28552262.95"
    assert not any(i.code == "FX_CARRYING_AMOUNT_RETAINED" for i in issues)
    excluded_issues = [i for i in issues if i.code == "FX_BALANCE_EXCLUDED_AS_NULL"]
    assert len(excluded_issues) == 1
    assert excluded_issues[0].action == "flagged"
    assert excluded_issues[0].amount_affected == Decimal("23010.00")

    # 4. UK 2310 override logged with action="assumed" and reflected in 2300 (Deferred income)
    override_issues = [i for i in issues if i.code == "MAPPING_OVERRIDE" and i.entity == "UK"]
    assert len(override_issues) == 1
    assert override_issues[0].action == "assumed"
    assert tb_by_code["2300"] != Decimal("0.00")

    # 5. All 12 required keys present in control_figures.json
    expected_keys = {
        "group_revenue",
        "group_profit",
        "profit_owners",
        "profit_nci",
        "nci_closing",
        "goodwill_closing",
        "translation_reserve_movement",
        "total_assets",
        "total_equity",
        "intercompany_difference",
        "sgd_bank_gbp",
        "journals",
    }
    assert set(ctrl.keys()) == expected_keys
    assert result.journals.approved_count == 17
    assert result.journals.rejected_count == 3


def test_lineage_and_all_seven_output_files(written_outputs: dict[str, Path]) -> None:
    expected_filenames = {
        "issues.json",
        "consolidated_tb.csv",
        "balance_sheet.json",
        "profit_and_loss.json",
        "changes_in_equity.json",
        "eliminations.csv",
        "control_figures.json",
    }
    actual_filenames = {p.name for p in written_outputs.values()}
    assert actual_filenames == expected_filenames

    for path in written_outputs.values():
        assert path.exists(), f"Missing output file {path}"
        assert path.stat().st_size > 0

    # Every row in consolidated_tb.csv has non-empty source_rows
    with written_outputs["consolidated_tb"].open("r", encoding="utf-8", newline="") as handle:
        tb_rows = list(csv.DictReader(handle))
    assert len(tb_rows) == 31
    for row in tb_rows:
        assert row["source_rows"].strip() != "", f"Empty source_rows for {row['account_code']}"

    # Every row in eliminations.csv has non-empty source_rows and balanced entry groups
    with written_outputs["eliminations"].open("r", encoding="utf-8", newline="") as handle:
        elim_rows = list(csv.DictReader(handle))
    assert len(elim_rows) > 0
    by_entry: dict[str, Decimal] = {}
    for row in elim_rows:
        assert row["source_rows"].strip() != "", f"Empty source_rows for {row['entry_id']}"
        by_entry[row["entry_id"]] = by_entry.get(row["entry_id"], Decimal("0")) + Decimal(row["amount_gbp"])
    for entry_id, net in by_entry.items():
        assert abs(net) <= Decimal("0.02"), f"Elimination {entry_id} out of balance: {net}"

    # Valid JSON structure for all JSON outputs
    for key in ("issues", "balance_sheet", "profit_and_loss", "changes_in_equity", "control_figures"):
        parsed = json.loads(written_outputs[key].read_text(encoding="utf-8"))
        assert isinstance(parsed, (dict, list))
