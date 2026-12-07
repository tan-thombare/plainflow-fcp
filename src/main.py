"""Single-command CLI entrypoint for the multi-entity financial consolidation pipeline."""

from __future__ import annotations

import argparse
import csv
import json
from decimal import Decimal
from pathlib import Path
from typing import Sequence

from src.consolidate import consolidate
from src.ingest import ingest_all
from src.journals import JournalTriageResult, LLMReviewerProtocol, triage_journals
from src.models import ConsolidationResult
from src.statements import write_all_outputs
from src.validate import run_inspector


def run_self_checks(result: ConsolidationResult, written_paths: dict[str, Path]) -> list[str]:
    """Verify post-consolidation accounting identities and provenance lineage."""
    checks: list[str] = []

    # 1. Consolidated TB sums to 0.00 (known balances + excluded carrying amounts of unvalued FX items).
    unrounded_known_tb_sum = sum((row.known_balance_gbp for row in result.consolidated_tb), Decimal("0"))
    if abs(unrounded_known_tb_sum + result.excluded_carrying_gbp) > Decimal("1e-18"):
        raise AssertionError(
            f"Unrounded consolidated TB sum != 0: known={unrounded_known_tb_sum}, "
            f"excluded_carrying={result.excluded_carrying_gbp}"
        )

    with written_paths["consolidated_tb"].open("r", encoding="utf-8", newline="") as handle:
        tb_rows = list(csv.DictReader(handle))
    csv_known_tb_sum = sum((Decimal(row["known_balance_gbp"]) for row in tb_rows), Decimal("0"))
    if abs(csv_known_tb_sum + result.excluded_carrying_gbp) > Decimal("0.02"):
        raise AssertionError(
            f"Serialized consolidated_tb.csv out of balance: known={csv_known_tb_sum}, "
            f"excluded_carrying={result.excluded_carrying_gbp}"
        )
    unvalued_codes = {item.group_account_code for item in result.unvalued_fx_items}
    for row in tb_rows:
        if not row["source_rows"].strip():
            raise AssertionError(f"Empty source_rows lineage in consolidated_tb.csv for {row['account_code']}")
        if row["account_code"] in unvalued_codes and row["balance_gbp"] != "null":
            raise AssertionError(
                f"Expected balance_gbp='null' for unvalued FX account {row['account_code']}, got {row['balance_gbp']}"
            )
    pres_ccy = result.metadata.presentation_currency if result.metadata else "GBP"
    checks.append(
        f"TB reconciles to 0.00 {pres_ccy} (known CSV sum: {csv_known_tb_sum:.2f}, "
        f"excluded unvalued FX carrying: {result.excluded_carrying_gbp:.2f}, {len(tb_rows)} accounts with lineage)"
    )

    # 2. Assets == Liabilities + Equity (or null totals + known dual-field identity when FX rate is missing).
    unrounded_bs_diff = abs(
        (result.known_total_assets + result.excluded_bs_carrying_gbp)
        - (result.known_total_liabilities + result.known_total_equity)
    )
    if unrounded_bs_diff > Decimal("1e-12"):
        raise AssertionError(
            f"Balance sheet identity failed: KnownAssets({result.known_total_assets}) + "
            f"ExcludedCarrying({result.excluded_bs_carrying_gbp}) != "
            f"KnownLiabilities({result.known_total_liabilities}) + KnownEquity({result.known_total_equity})"
        )

    bs_json = json.loads(written_paths["balance_sheet"].read_text(encoding="utf-8"))
    if result.unvalued_fx_items:
        if bs_json["total_assets"] is not None and any(i.account_type == "Asset" for i in result.unvalued_fx_items):
            raise AssertionError("Expected null total_assets when an asset has missing closing FX rate")
        if bs_json["total_equity"] is not None and any(i.statement == "BS" for i in result.unvalued_fx_items):
            raise AssertionError("Expected null total_equity when a BS item has missing closing FX rate")
        if bs_json["total_liabilities_and_equity"] is not None and any(i.statement == "BS" for i in result.unvalued_fx_items):
            raise AssertionError("Expected null total_liabilities_and_equity when a BS item has missing closing FX rate")
        bs_json_diff = abs(
            (Decimal(bs_json["known_total_assets"]) + Decimal(bs_json["excluded_carrying_gbp"]))
            - (Decimal(bs_json["known_total_liabilities"]) + Decimal(bs_json["known_total_equity"]))
        )
        if bs_json_diff > Decimal("0.02"):
            raise AssertionError(f"Serialized balance_sheet.json out of balance by {bs_json_diff}")
        checks.append(
            f"Assets=null (known {bs_json['known_total_assets']} + excluded {bs_json['excluded_carrying_gbp']}) == "
            f"Liabilities ({bs_json['known_total_liabilities']}) + Known Equity ({bs_json['known_total_equity']})"
        )
    else:
        bs_json_diff = abs(
            Decimal(bs_json["total_assets"])
            - (Decimal(bs_json["total_liabilities"]) + Decimal(bs_json["total_equity"]))
        )
        if bs_json_diff > Decimal("0.02"):
            raise AssertionError(f"Serialized balance_sheet.json out of balance by {bs_json_diff}")
        checks.append(
            f"Assets ({bs_json['total_assets']}) == Liabilities ({bs_json['total_liabilities']}) + Equity ({bs_json['total_equity']})"
        )

    # 3. group_profit == profit_owners + profit_nci.
    unrounded_pl_diff = abs(result.group_profit - (result.profit_owners + result.profit_nci))
    if unrounded_pl_diff > Decimal("1e-12"):
        raise AssertionError(
            f"Profit split identity failed: {result.group_profit} != {result.profit_owners} + {result.profit_nci}"
        )
    pl_json = json.loads(written_paths["profit_and_loss"].read_text(encoding="utf-8"))
    pl_json_diff = abs(
        Decimal(pl_json["group_profit"])
        - (Decimal(pl_json["profit_owners"]) + Decimal(pl_json["profit_nci"]))
    )
    if pl_json_diff > Decimal("0.02"):
        raise AssertionError(f"Serialized profit_and_loss.json profit split mismatch by {pl_json_diff}")
    checks.append(
        f"Group Profit ({pl_json['group_profit']}) == Owners ({pl_json['profit_owners']}) + NCI ({pl_json['profit_nci']})"
    )

    # 4. Lineage non-empty in eliminations.csv and changes_in_equity.json.
    with written_paths["eliminations"].open("r", encoding="utf-8", newline="") as handle:
        elim_rows = list(csv.DictReader(handle))
    if not elim_rows:
        raise AssertionError("eliminations.csv is empty")
    for row in elim_rows:
        if not row["source_rows"].strip():
            raise AssertionError(f"Empty source_rows lineage in eliminations.csv for {row['entry_id']}")

    eq_json = json.loads(written_paths["changes_in_equity"].read_text(encoding="utf-8"))
    if not eq_json.get("source_rows"):
        raise AssertionError("Empty source_rows lineage in changes_in_equity.json")
    checks.append(f"All lineage non-empty ({len(elim_rows)} elimination lines, equity bridge verified)")

    return checks


def print_summary(
    result: ConsolidationResult,
    triage: JournalTriageResult,
    written_paths: dict[str, Path],
    checks: list[str],
) -> None:
    """Print a clean terminal summary of the 12 control figures, issues, and checks."""
    ctrl = json.loads(written_paths["control_figures"].read_text(encoding="utf-8"))

    meta = result.metadata
    pres_ccy = meta.presentation_currency if meta else "GBP"
    banner = (
        f"{meta.group_name.upper()} {meta.period_label.upper()} CONSOLIDATION SUMMARY ({pres_ccy})"
        if meta
        else f"CONSOLIDATION SUMMARY ({pres_ccy})"
    )
    print("=" * 72)
    print(banner)
    print("=" * 72)
    print(f"  group_revenue               : {ctrl['group_revenue']}")
    print(f"  group_profit                : {ctrl['group_profit']}")
    print(f"  profit_owners               : {ctrl['profit_owners']}")
    print(f"  profit_nci                  : {ctrl['profit_nci']}")
    print(f"  nci_closing                 : {ctrl['nci_closing']}")
    print(f"  goodwill_closing            : {ctrl['goodwill_closing']}")
    print(f"  translation_reserve_movement: {ctrl['translation_reserve_movement']}")
    sgd = ctrl["sgd_bank_gbp"]
    assets_disp = (
        ctrl["total_assets"]
        if ctrl["total_assets"] is not None
        else f"null (known: {sgd.get('known_total_assets')}, excluded carrying: {sgd.get('excluded_carrying_gbp')})"
    )
    equity_disp = (
        ctrl["total_equity"]
        if ctrl["total_equity"] is not None
        else f"null (known: {sgd.get('known_total_equity')})"
    )
    print(f"  total_assets                : {assets_disp}")
    print(f"  total_equity                : {equity_disp}")

    ic = ctrl["intercompany_difference"]
    print(
        f"  intercompany_difference     : BS={ic['bs_total_difference_gbp']} "
        f"(in-transit {ic['in_transit_doc_ref']}: {ic['in_transit_gbp']}, "
        f"FX retransl: {ic['bs_fx_retranslation_gbp']}); "
        f"PL FX diff={ic['pl_fx_rate_difference_gbp']}; "
        f"net_after_elim={ic['net_after_elimination_gbp']}"
    )
    sgd = ctrl["sgd_bank_gbp"]
    print(f"  sgd_bank_gbp                : {sgd['value']} ({sgd['reason']})")
    print(
        f"  journals                    : posted={triage.counts['posted']}, "
        f"rejected={triage.counts['rejected']}, held_for_review={triage.counts['held_for_review']}"
    )

    print("\nISSUES LOGGED:")
    for idx, issue in enumerate(result.issues, start=1):
        loc = f"{issue.file}:L{issue.line}" if issue.line is not None else issue.file
        amt_str = f" | {issue.amount_affected} {issue.currency or ''}".rstrip() if issue.amount_affected is not None else ""
        print(f"  {idx:2d}. [{issue.action.upper()}] {issue.code} ({issue.entity or 'GROUP'} @ {loc}{amt_str})")
        print(f"      {issue.message}")

    print("\nPOST-CONSOLIDATION SELF-CHECKS (PASSED):")
    for check in checks:
        print(f"  [OK] {check}")

    print("\nWRITTEN OUTPUTS:")
    for name, path in written_paths.items():
        print(f"  - {name}: {path}")
    print("=" * 72)


def run_pipeline(
    *,
    data_dir: Path = Path("data"),
    output_dir: Path = Path("output"),
    initials: str | None = None,
    use_llm: bool = True,
    llm_client: LLMReviewerProtocol | None = None,
    show_llm_io: bool = True,
) -> tuple[ConsolidationResult, JournalTriageResult, dict[str, Path], list[str]]:
    """Execute full Part 1 + Part 2 + Part 3 consolidation pipeline."""
    data, ingest_issues = ingest_all(data_dir)
    issues = [*ingest_issues, *run_inspector(data)]
    triage = triage_journals(
        data.journals,
        data,
        issues,
        use_llm=use_llm,
        llm_client=llm_client,
        show_llm_io=show_llm_io,
    )
    result = consolidate(
        data,
        triage.posted,
        issues,
        journal_counts=triage.counts,
    )
    written_paths = write_all_outputs(result, output_dir, initials=initials)
    checks = run_self_checks(result, written_paths)
    return result, triage, written_paths, checks


def build_parser() -> argparse.ArgumentParser:
    """Create CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="python -m src.main",
        description="Multi-entity financial consolidation & AI journal review pipeline.",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path("./data"),
        help="Input data directory (default: ./data)",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("./output"),
        help="Output directory for the 7 generated artifacts (default: ./output)",
    )
    parser.add_argument(
        "--initials",
        type=str,
        default=None,
        help="Optional suffix for control_figures_<initials>.json (default: control_figures.json)",
    )
    parser.add_argument(
        "--no-llm",
        action="store_true",
        default=False,
        help="Skip Stage B LLM call and use deterministic duplicate heuristics.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint."""
    args = build_parser().parse_args(argv)
    result, triage, written_paths, checks = run_pipeline(
        data_dir=args.data_dir,
        output_dir=args.output_dir,
        initials=args.initials,
        use_llm=not args.no_llm,
    )
    print_summary(result, triage, written_paths, checks)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
