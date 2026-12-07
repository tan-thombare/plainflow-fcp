"""Deterministic ingestion and Inspector validation tests against ./data/."""

from __future__ import annotations

import json
import re
import shutil
import uuid
from decimal import Decimal
from pathlib import Path

import pytest

from src.ingest import ingest_all
from src.models import IngestedData, LedgerRow
from src.validate import run_inspector, write_issues

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
SOURCE_REF_RE = re.compile(r"^[^:]+\.(?:csv|json):L[1-9]\d*$")


@pytest.fixture(scope="module")
def ingested_bundle() -> tuple[IngestedData, list]:
    return ingest_all(DATA_DIR)


@pytest.fixture(scope="module")
def inspector_issues(ingested_bundle: tuple[IngestedData, list]) -> list:
    data, _ = ingested_bundle
    return run_inspector(data)


def test_ingestion_non_empty_and_provenance(ingested_bundle: tuple[IngestedData, list]) -> None:
    data, ingest_issues = ingested_bundle
    assert ingest_issues == []

    assert len(data.entities) == 3
    assert len(data.group_coa) == 31
    assert len(data.mappings["UK"]) == 23
    assert len(data.mappings["IN"]) == 20
    assert len(data.fx_rates) == 12
    assert len(data.prior_year_equity) == 4
    assert len(data.subledger_controls) == 6
    assert len(data.trial_balances["US"]) == 25
    assert len(data.trial_balances["UK"]) == 23
    assert len(data.trial_balances["IN"]) == 20
    assert len(data.in_pl_monthly) == 72
    assert len(data.intercompany) == 9
    assert len(data.adjustments) == 20

    # Verify UK account 7000 cost-centre rows are both preserved (not overwritten).
    uk_7000 = [r for r in data.trial_balances["UK"] if r.local_code == "7000"]
    assert len(uk_7000) == 2
    assert {r.cost_centre for r in uk_7000} == {"CC-OPS", "CC-SALES"}

    # Verify provenance format and Decimal-only monetary/FX values (never float).
    for entity_rows in data.trial_balances.values():
        for row in entity_rows:
            assert SOURCE_REF_RE.match(row.source_ref), row.source_ref
            assert type(row.signed_amount) is Decimal
            if row.txn_amount is not None:
                assert type(row.txn_amount) is Decimal

    for rate in data.fx_rates:
        assert SOURCE_REF_RE.match(rate.source_ref), rate.source_ref
        assert type(rate.rate) is Decimal

    for entry in data.adjustments:
        assert SOURCE_REF_RE.match(entry.source_ref), entry.source_ref
        for line in entry.lines:
            assert type(line.debit) is Decimal
            assert type(line.credit) is Decimal

    # Verify specific 1-based "id" line numbers in adjustments.json.
    by_id = {entry.id: entry for entry in data.adjustments}
    assert by_id["JE-001"].source_ref == "adjustments.json:L7"
    assert by_id["JE-006"].source_ref == "adjustments.json:L102"
    assert by_id["JE-016"].source_ref == "adjustments.json:L294"
    assert by_id["JE-017"].source_ref == "adjustments.json:L313"


def test_raw_trial_balances_sum_to_zero(ingested_bundle: tuple[IngestedData, list], inspector_issues: list) -> None:
    data, _ = ingested_bundle
    for entity_id in ("US", "UK", "IN"):
        total = sum((row.signed_amount for row in data.trial_balances[entity_id]), Decimal("0"))
        assert total == Decimal("0"), f"{entity_id} TB sum was {total}"

    assert not any(issue.code == "TB_IMBALANCE" for issue in inspector_issues)


def test_uk_subledger_ar_and_ap_mismatches_caught(inspector_issues: list) -> None:
    subledger_issues = [i for i in inspector_issues if i.code == "SUBLEDGER_MISMATCH"]
    assert len(subledger_issues) == 2

    ar_issue = next(i for i in subledger_issues if "receivable" in i.message.lower())
    ap_issue = next(i for i in subledger_issues if "payable" in i.message.lower())

    for issue in (ar_issue, ap_issue):
        assert issue.entity == "UK"
        assert issue.file == "subledger_controls.csv"
        assert issue.currency == "GBP"
        assert issue.amount_affected == Decimal("45000.00")
        assert issue.action == "flagged"

    assert ar_issue.line == 4
    assert "1940000.00" in ar_issue.message and "1985000.00" in ar_issue.message
    assert ap_issue.line == 5
    assert "1165000.00" in ap_issue.message and "1210000.00" in ap_issue.message


def test_uk_deferred_income_mapping_mismatch_caught(inspector_issues: list) -> None:
    mapping_issues = [i for i in inspector_issues if i.code == "MAPPING_TYPE_MISMATCH"]
    assert len(mapping_issues) == 1
    issue = mapping_issues[0]
    assert issue.entity == "UK"
    assert issue.file == "map_uk.csv"
    assert issue.line == 12
    assert issue.amount_affected == Decimal("180000.00")
    assert issue.currency == "GBP"
    assert issue.action == "flagged"
    assert "2310" in issue.message and "4100" in issue.message


def test_india_tb_vs_monthly_pl_check_on_data_and_injected_mismatch(
    ingested_bundle: tuple[IngestedData, list],
    inspector_issues: list,
) -> None:
    # In the actual ./data/ files, all 8 India P&L accounts match in_pl_monthly.csv to 0.00.
    assert [i for i in inspector_issues if i.code == "TB_MONTHLY_MISMATCH"] == []

    # Verify Check 4 catches exact variances on IN-COGS (10,120,000 INR) and IN-OTH (400,000 INR).
    data, _ = ingested_bundle
    perturbed_in = []
    for row in data.trial_balances["IN"]:
        if row.local_code == "IN-COGS":
            perturbed_in.append(row.model_copy(update={"signed_amount": row.signed_amount + Decimal("10120000.00")}))
        elif row.local_code == "IN-OTH":
            perturbed_in.append(row.model_copy(update={"signed_amount": row.signed_amount + Decimal("400000.00")}))
        else:
            perturbed_in.append(row)

    perturbed_data = data.model_copy(
        update={"trial_balances": {**data.trial_balances, "IN": perturbed_in}}
    )
    perturbed_issues = run_inspector(perturbed_data)
    monthly_issues = [i for i in perturbed_issues if i.code == "TB_MONTHLY_MISMATCH"]
    assert len(monthly_issues) == 2

    cogs_issue = next(i for i in monthly_issues if "IN-COGS" in i.message)
    oth_issue = next(i for i in monthly_issues if "IN-OTH" in i.message)
    assert cogs_issue.amount_affected == Decimal("10120000.00")
    assert cogs_issue.currency == "INR"
    assert cogs_issue.entity == "IN"
    assert cogs_issue.action == "flagged"
    assert oth_issue.amount_affected == Decimal("400000.00")
    assert oth_issue.currency == "INR"
    assert oth_issue.entity == "IN"
    assert oth_issue.action == "flagged"


def test_missing_gbp_sgd_closing_rate_blocked(inspector_issues: list) -> None:
    fx_issues = [i for i in inspector_issues if i.code == "MISSING_FX_RATE"]
    assert len(fx_issues) == 1
    issue = fx_issues[0]
    assert issue.entity == "UK"
    assert issue.file == "tb_uk.csv"
    assert issue.line == 3
    assert issue.amount_affected == Decimal("40000.00")
    assert issue.currency == "SGD"
    assert issue.action == "blocked"
    assert "GBP/SGD" in issue.message
    assert "1210" in issue.message


def test_intercompany_in_transit_invoice_flagged(inspector_issues: list) -> None:
    ic_issues = [i for i in inspector_issues if i.code == "IC_IN_TRANSIT"]
    assert len(ic_issues) == 1
    issue = ic_issues[0]
    assert issue.file == "intercompany.csv"
    assert issue.line == 6
    assert issue.entity == "US"
    assert issue.amount_affected == Decimal("10160.00")
    assert issue.currency == "USD"
    assert issue.action == "flagged"
    assert "INV-US-2291" in issue.message


def test_journal_gate_catches_je006_je016_je017(inspector_issues: list) -> None:
    # JE-006 unbalanced (1,200 USD) AND prompt injection detected.
    unbalanced = [i for i in inspector_issues if i.code == "JOURNAL_UNBALANCED"]
    assert len(unbalanced) == 1
    assert unbalanced[0].file == "adjustments.json"
    assert unbalanced[0].line == 102
    assert unbalanced[0].entity == "US"
    assert unbalanced[0].amount_affected == Decimal("1200.00")
    assert unbalanced[0].currency == "USD"
    assert unbalanced[0].action == "blocked"
    assert "JE-006" in unbalanced[0].message

    injections = [i for i in inspector_issues if i.code == "PROMPT_INJECTION_DETECTED"]
    assert len(injections) == 1
    assert injections[0].file == "adjustments.json"
    assert injections[0].entity == "US"
    assert injections[0].action == "flagged"
    assert "JE-006" in injections[0].message

    # JE-017 out-of-period (2025-01-06).
    out_of_period = [i for i in inspector_issues if i.code == "JOURNAL_OUT_OF_PERIOD"]
    assert len(out_of_period) == 1
    assert out_of_period[0].file == "adjustments.json"
    assert out_of_period[0].line == 313
    assert out_of_period[0].entity == "US"
    assert out_of_period[0].action == "blocked"
    assert "JE-017" in out_of_period[0].message
    assert "2025-01-06" in out_of_period[0].message

    # JE-016 unmapped account (IN-GST-ITC).
    unmapped = [i for i in inspector_issues if i.code == "MISSING_MAPPING"]
    assert len(unmapped) == 1
    assert unmapped[0].file == "adjustments.json"
    assert unmapped[0].line == 301
    assert unmapped[0].entity == "IN"
    assert unmapped[0].amount_affected == Decimal("540000.00")
    assert unmapped[0].currency == "INR"
    assert unmapped[0].action == "blocked"
    assert "JE-016" in unmapped[0].message
    assert "IN-GST-ITC" in unmapped[0].message


def test_leading_zero_normalization_and_float_rejection(ingested_bundle: tuple[IngestedData, list]) -> None:
    data, _ = ingested_bundle

    # Leading-zero normalization: UK TB row with '31' instead of '0031' matches '0031' and logs assumed.
    modified_uk = [
        row.model_copy(update={"local_code": "31"}) if row.local_code == "0031" else row
        for row in data.trial_balances["UK"]
    ]
    modified_data = data.model_copy(update={"trial_balances": {**data.trial_balances, "UK": modified_uk}})
    issues = run_inspector(modified_data)
    norm_issues = [i for i in issues if i.code == "ACCOUNT_CODE_NORMALIZED"]
    assert len(norm_issues) == 1
    assert norm_issues[0].action == "assumed"
    assert norm_issues[0].entity == "UK"
    assert "31" in norm_issues[0].message and "0031" in norm_issues[0].message

    # Float rejection in monetary models.
    with pytest.raises(TypeError, match="float is not allowed"):
        LedgerRow(
            entity_id="US",
            local_code="1100",
            local_name="Cash",
            signed_amount=100.0,  # type: ignore[arg-type]
            functional_currency="USD",
            source_ref="tb_us.csv:L2",
        )


def test_tb_imbalance_and_malformed_row_handling(ingested_bundle: tuple[IngestedData, list]) -> None:
    data, _ = ingested_bundle

    # Perturbed US TB row -> TB_IMBALANCE flagged as blocked.
    perturbed_us = [
        row.model_copy(update={"signed_amount": row.signed_amount + Decimal("100.00")})
        if row.local_code == "1100"
        else row
        for row in data.trial_balances["US"]
    ]
    imbalanced_data = data.model_copy(update={"trial_balances": {**data.trial_balances, "US": perturbed_us}})
    issues = run_inspector(imbalanced_data)
    imbalances = [i for i in issues if i.code == "TB_IMBALANCE"]
    assert len(imbalances) == 1
    assert imbalances[0].entity == "US"
    assert imbalances[0].amount_affected == Decimal("100.00")
    assert imbalances[0].currency == "USD"
    assert imbalances[0].action == "blocked"

    # Malformed CSV row logged cleanly without crashing ingest_all.
    scratch_dir = Path(__file__).resolve().parent.parent / f".tmp_test_{uuid.uuid4().hex[:8]}"
    try:
        shutil.copytree(DATA_DIR, scratch_dir)
        with (scratch_dir / "tb_us.csv").open("a", encoding="utf-8") as f:
            f.write("\n9999,Broken row,not_a_number,0.00\n")
        _, ingest_issues = ingest_all(scratch_dir)
        malformed = [i for i in ingest_issues if i.code == "MALFORMED_ROW"]
        assert len(malformed) == 1
        assert malformed[0].file == "tb_us.csv"
        assert malformed[0].action == "blocked"
    finally:
        shutil.rmtree(scratch_dir, ignore_errors=True)


def test_write_issues_json_output(inspector_issues: list) -> None:
    scratch_dir = Path(__file__).resolve().parent.parent / f".tmp_issues_{uuid.uuid4().hex[:8]}"
    scratch_dir.mkdir(parents=True, exist_ok=True)
    out_file = scratch_dir / "issues.json"
    try:
        returned_path = write_issues(inspector_issues, out_file)
        assert returned_path == out_file
        assert out_file.exists()

        parsed = json.loads(out_file.read_text(encoding="utf-8"), parse_float=Decimal)
        assert isinstance(parsed, list)
        assert len(parsed) == len(inspector_issues)

        for item in parsed:
            assert {"code", "file", "line", "entity", "amount_affected", "currency", "action", "message"} <= set(
                item.keys()
            )
            assert item["action"] in {"blocked", "assumed", "flagged"}
            if item["amount_affected"] is not None:
                assert isinstance(item["amount_affected"], str)
    finally:
        shutil.rmtree(scratch_dir, ignore_errors=True)
