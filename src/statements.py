"""Deterministic financial statement and control-figure writers (round only at output)."""

from __future__ import annotations

import csv
import json
import re
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from src.models import ConsolidationMetadata, ConsolidationResult
from src.validate import write_issues

DEFAULT_INITIALS = ""


def _require_metadata(result: ConsolidationResult) -> ConsolidationMetadata:
    if result.metadata is None:
        raise ValueError("ConsolidationResult.metadata is required to serialize statements")
    return result.metadata


def _equity_closing_amount(account_name: str, result: ConsolidationResult) -> Decimal:
    eq = result.equity_bridge
    name_lower = account_name.lower()
    if "share capital" in name_lower:
        return eq.closing_share_capital
    if "retained earnings" in name_lower:
        return eq.closing_retained_earnings
    if "translation" in name_lower:
        return eq.closing_translation_reserve
    if "non-controlling" in name_lower:
        return eq.closing_nci
    raise ValueError(f"Unrecognized equity account '{account_name}'")


def _equity_opening_amount(account_name: str, result: ConsolidationResult) -> Decimal:
    eq = result.equity_bridge
    name_lower = account_name.lower()
    if "share capital" in name_lower:
        return eq.opening_share_capital
    if "retained earnings" in name_lower:
        return eq.opening_retained_earnings
    if "translation" in name_lower:
        return eq.opening_translation_reserve
    if "non-controlling" in name_lower:
        return eq.opening_nci
    raise ValueError(f"Unrecognized equity account '{account_name}'")


def _equity_json_key(account_code: str, account_name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", account_name.strip().lower()).strip("_")
    return f"{account_code}_{slug}"


def _round2(value: Decimal) -> Decimal:
    """Round a Decimal to 2 decimal places using ROUND_HALF_UP, normalizing -0.00 to 0.00."""
    if isinstance(value, float):
        raise TypeError("float is not allowed for monetary amounts; use Decimal")
    rounded = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return Decimal("0.00") if rounded == Decimal("0") else rounded


def _fmt2(value: Decimal) -> str:
    """Format a Decimal rounded to 2 decimal places as an exact string."""
    return f"{_round2(value):.2f}"


def _fmt2_opt(value: Decimal | None) -> str | None:
    """Format an optional Decimal rounded to 2 decimal places, preserving None as null."""
    return _fmt2(value) if value is not None else None


def write_consolidated_tb(result: ConsolidationResult, output_dir: Path = Path("output")) -> Path:
    """Write consolidated_tb.csv with exact columns, null markers for unvalued FX rows, and 2dp balances."""
    output_dir.mkdir(parents=True, exist_ok=True)
    out_path = output_dir / "consolidated_tb.csv"
    with out_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            ["account_code", "account_name", "account_type", "statement", "balance_gbp", "known_balance_gbp", "source_rows"]
        )
        for row in result.consolidated_tb:
            writer.writerow(
                [
                    row.account_code,
                    row.account_name,
                    row.account_type,
                    row.statement,
                    _fmt2(row.balance_gbp) if row.balance_gbp is not None else "null",
                    _fmt2(row.known_balance_gbp),
                    "; ".join(row.source_rows),
                ]
            )
    return out_path


def write_eliminations(result: ConsolidationResult, output_dir: Path = Path("output")) -> Path:
    """Write eliminations.csv with every elimination entry and source_rows lineage."""
    output_dir.mkdir(parents=True, exist_ok=True)
    out_path = output_dir / "eliminations.csv"
    with out_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["entry_id", "description", "account_code", "amount_gbp", "source_rows"])
        for line in result.eliminations:
            writer.writerow(
                [
                    line.entry_id,
                    line.description,
                    line.account_code,
                    _fmt2(line.amount_gbp),
                    "; ".join(line.source_rows),
                ]
            )
    return out_path


def write_balance_sheet(result: ConsolidationResult, output_dir: Path = Path("output")) -> Path:
    """Write structured balance_sheet.json with dual-field known totals and null for unvalued FX items."""
    meta = _require_metadata(result)
    output_dir.mkdir(parents=True, exist_ok=True)
    out_path = output_dir / "balance_sheet.json"

    assets = []
    for row in result.consolidated_tb:
        if row.account_type != "Asset":
            continue
        item: dict[str, object] = {
            "account_code": row.account_code,
            "account_name": row.account_name,
            "amount_gbp": _fmt2_opt(row.balance_gbp),
        }
        if row.balance_gbp is None:
            item["known_amount_gbp"] = _fmt2(row.known_balance_gbp)
        item["source_rows"] = row.source_rows
        assets.append(item)

    liabilities = []
    for row in result.consolidated_tb:
        if row.account_type != "Liability":
            continue
        item = {
            "account_code": row.account_code,
            "account_name": row.account_name,
            "amount_gbp": _fmt2(-row.balance_gbp) if row.balance_gbp is not None else None,
        }
        if row.balance_gbp is None:
            item["known_amount_gbp"] = _fmt2(-row.known_balance_gbp)
        item["source_rows"] = row.source_rows
        liabilities.append(item)

    equity = []
    for row in result.consolidated_tb:
        if row.account_type != "Equity":
            continue
        known_eq = _equity_closing_amount(row.account_name, result)
        name_lower = row.account_name.lower()
        is_null_eq = (result.total_equity is None and "retained earnings" in name_lower) or (
            result.translation_reserve_movement is None and "translation" in name_lower
        )
        item = {
            "account_code": row.account_code,
            "account_name": row.account_name,
            "amount_gbp": None if is_null_eq else _fmt2(known_eq),
        }
        if is_null_eq:
            item["known_amount_gbp"] = _fmt2(known_eq)
        item["source_rows"] = row.source_rows
        equity.append(item)

    total_liabilities_and_equity = (
        _fmt2(result.total_liabilities + result.total_equity)
        if result.total_liabilities is not None and result.total_equity is not None
        else None
    )
    unvalued_bs_items = [
        {
            "entity": item.entity,
            "local_code": item.local_code,
            "local_name": item.local_name,
            "group_account_code": item.group_account_code,
            "group_account_name": item.group_account_name,
            "txn_currency": item.txn_currency,
            "txn_amount": _fmt2(item.txn_amount),
            "functional_currency": item.functional_currency,
            "excluded_carrying_gbp": _fmt2(item.excluded_carrying_gbp),
            "value_gbp": None,
            "reason": item.reason,
            "source_rows": item.source_rows,
        }
        for item in result.unvalued_fx_items
        if item.statement == "BS"
    ]

    payload = {
        "currency": meta.presentation_currency,
        "as_of": meta.period_end,
        "assets": assets,
        "total_assets": _fmt2_opt(result.total_assets),
        "known_total_assets": _fmt2(result.known_total_assets),
        "liabilities": liabilities,
        "total_liabilities": _fmt2_opt(result.total_liabilities),
        "known_total_liabilities": _fmt2(result.known_total_liabilities),
        "equity": equity,
        "total_equity": _fmt2_opt(result.total_equity),
        "known_total_equity": _fmt2(result.known_total_equity),
        "total_liabilities_and_equity": total_liabilities_and_equity,
        "excluded_carrying_gbp": _fmt2(result.excluded_bs_carrying_gbp),
        "unvalued_fx_items": unvalued_bs_items,
    }
    out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return out_path


def write_profit_and_loss(result: ConsolidationResult, output_dir: Path = Path("output")) -> Path:
    """Write structured profit_and_loss.json with P&L breakdown and NCI split."""
    meta = _require_metadata(result)
    output_dir.mkdir(parents=True, exist_ok=True)
    out_path = output_dir / "profit_and_loss.json"

    revenue = [
        {
            "account_code": row.account_code,
            "account_name": row.account_name,
            "amount_gbp": _fmt2(-row.known_balance_gbp),
            "source_rows": row.source_rows,
        }
        for row in result.consolidated_tb
        if row.account_type == "Revenue"
    ]
    expenses = [
        {
            "account_code": row.account_code,
            "account_name": row.account_name,
            "amount_gbp": _fmt2(row.known_balance_gbp),
            "source_rows": row.source_rows,
        }
        for row in result.consolidated_tb
        if row.account_type == "Expense"
    ]
    total_expenses = sum(
        (row.known_balance_gbp for row in result.consolidated_tb if row.account_type == "Expense"), Decimal("0")
    )

    payload = {
        "currency": meta.presentation_currency,
        "period": meta.pl_period_description,
        "revenue": revenue,
        "total_revenue": _fmt2(result.group_revenue),
        "expenses": expenses,
        "total_expenses": _fmt2(total_expenses),
        "group_profit": _fmt2(result.group_profit),
        "profit_owners": _fmt2(result.profit_owners),
        "profit_nci": _fmt2(result.profit_nci),
    }
    out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return out_path


def write_changes_in_equity(result: ConsolidationResult, output_dir: Path = Path("output")) -> Path:
    """Write changes_in_equity.json anchored to prior_year_group.csv."""
    meta = _require_metadata(result)
    output_dir.mkdir(parents=True, exist_ok=True)
    out_path = output_dir / "changes_in_equity.json"
    eq = result.equity_bridge

    opening_total = (
        eq.opening_share_capital
        + eq.opening_retained_earnings
        + eq.opening_translation_reserve
        + eq.opening_nci
    )
    closing_total = (
        eq.closing_share_capital
        + eq.closing_retained_earnings
        + eq.closing_translation_reserve
        + eq.closing_nci
    )

    equity_rows = [row for row in result.consolidated_tb if row.account_type == "Equity"]
    opening_balances: dict[str, str] = {"as_of": meta.prior_year_as_of}
    closing_balances: dict[str, str | None] = {"as_of": meta.period_end}
    for row in equity_rows:
        key = _equity_json_key(row.account_code, row.account_name)
        opening_balances[key] = _fmt2(_equity_opening_amount(row.account_name, result))
        known_closing = _equity_closing_amount(row.account_name, result)
        name_lower = row.account_name.lower()
        is_null_eq = (result.total_equity is None and "retained earnings" in name_lower) or (
            result.translation_reserve_movement is None and "translation" in name_lower
        )
        closing_balances[key] = None if is_null_eq else _fmt2(known_closing)
        if is_null_eq:
            closing_balances[f"known_{key}"] = _fmt2(known_closing)
    opening_balances["total_opening_equity"] = _fmt2(opening_total)
    closing_balances["total_closing_equity"] = None if result.total_equity is None else _fmt2(closing_total)
    if result.total_equity is None:
        closing_balances["known_total_closing_equity"] = _fmt2(closing_total)

    movements: dict[str, str | None] = {
        "profit_owners": _fmt2(eq.profit_owners),
        "profit_nci": _fmt2(eq.profit_nci),
        "group_profit": _fmt2(eq.profit_owners + eq.profit_nci),
        "translation_reserve_movement": (
            None if result.translation_reserve_movement is None else _fmt2(eq.translation_reserve_movement)
        ),
        "acquisition_nci_at_spot": _fmt2(eq.acquisition_nci_spot),
        "nci_translation_reserve_movement": _fmt2(eq.nci_translation_reserve_movement),
    }
    if result.translation_reserve_movement is None:
        movements["known_translation_reserve_movement"] = _fmt2(eq.translation_reserve_movement)

    payload = {
        "currency": meta.presentation_currency,
        "period": meta.period_label,
        "opening_balances": opening_balances,
        "movements": movements,
        "closing_balances": closing_balances,
        "source_rows": eq.source_rows,
    }
    out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return out_path


def write_control_figures(
    result: ConsolidationResult,
    output_dir: Path = Path("output"),
    *,
    initials: str | None = None,
) -> Path:
    """Write control_figures.json (or control_figures_<initials>.json) with the 12 required keys."""
    output_dir.mkdir(parents=True, exist_ok=True)
    suffix = f"_{initials.strip()}" if initials and initials.strip() else ""
    out_path = output_dir / f"control_figures{suffix}.json"

    ic = result.intercompany_difference
    sgd_payload: dict[str, object] = {
        "value": _fmt2(result.sgd_bank_gbp.value) if result.sgd_bank_gbp.value is not None else None,
        "reason": result.sgd_bank_gbp.reason,
    }
    if result.sgd_bank_gbp.excluded_carrying_gbp is not None:
        sgd_payload["excluded_carrying_gbp"] = _fmt2(result.sgd_bank_gbp.excluded_carrying_gbp)
    if result.sgd_bank_gbp.known_total_assets is not None:
        sgd_payload["known_total_assets"] = _fmt2(result.sgd_bank_gbp.known_total_assets)
    if result.sgd_bank_gbp.known_total_equity is not None:
        sgd_payload["known_total_equity"] = _fmt2(result.sgd_bank_gbp.known_total_equity)

    payload = {
        "group_revenue": _fmt2(result.group_revenue),
        "group_profit": _fmt2(result.group_profit),
        "profit_owners": _fmt2(result.profit_owners),
        "profit_nci": _fmt2(result.profit_nci),
        "nci_closing": _fmt2(result.nci_closing),
        "goodwill_closing": _fmt2(result.goodwill_closing),
        "translation_reserve_movement": _fmt2_opt(result.translation_reserve_movement),
        "total_assets": _fmt2_opt(result.total_assets),
        "total_equity": _fmt2_opt(result.total_equity),
        "intercompany_difference": {
            "in_transit_doc_ref": ic.in_transit_doc_ref,
            "in_transit_usd": _fmt2(ic.in_transit_usd),
            "in_transit_gbp": _fmt2(ic.in_transit_gbp),
            "bs_fx_retranslation_gbp": _fmt2(ic.bs_fx_retranslation_gbp),
            "bs_total_difference_gbp": _fmt2(ic.bs_total_difference_gbp),
            "pl_fx_rate_difference_gbp": _fmt2(ic.pl_fx_rate_difference_gbp),
            "net_after_elimination_gbp": _fmt2(ic.net_after_elimination_gbp),
            "causes": ic.causes,
        },
        "sgd_bank_gbp": sgd_payload,
        "journals": result.journals.model_dump(mode="json"),
    }
    out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return out_path


def write_all_outputs(
    result: ConsolidationResult,
    output_dir: Path = Path("output"),
    *,
    initials: str | None = None,
) -> dict[str, Path]:
    """Write all 7 consolidation outputs to output_dir and return their paths."""
    return {
        "issues": write_issues(result.issues, output_dir / "issues.json"),
        "consolidated_tb": write_consolidated_tb(result, output_dir),
        "balance_sheet": write_balance_sheet(result, output_dir),
        "profit_and_loss": write_profit_and_loss(result, output_dir),
        "changes_in_equity": write_changes_in_equity(result, output_dir),
        "eliminations": write_eliminations(result, output_dir),
        "control_figures": write_control_figures(result, output_dir, initials=initials),
    }
