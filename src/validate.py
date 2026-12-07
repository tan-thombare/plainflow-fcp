"""Deterministic validation engine (The Inspector) for multi-entity consolidation."""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict, deque
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from src.models import (
    AccountMapping,
    FXRate,
    GroupAccount,
    IngestedData,
    Issue,
    LedgerRow,
)
from src.security import detect_prompt_injection, scan_journal_entry_security


def resolve_consolidation_context(data: IngestedData) -> tuple[str, str, date, date, str]:
    """Derive (group_name, period_label, period_start, period_end, presentation_currency) from ingested data."""
    policies = data.group_policies

    # 1. Presentation currency.
    pres_ccy = policies.presentation_currency if policies and policies.presentation_currency else None
    if not pres_ccy:
        closing_bases = [r.base_currency for r in data.fx_rates if r.rate_type == "closing"]
        if closing_bases:
            pres_ccy = Counter(closing_bases).most_common(1)[0][0]
        elif data.entities:
            pres_ccy = data.entities[0].functional_currency
        else:
            pres_ccy = "GBP"

    # 2. Period end.
    period_end = policies.period_end if policies and policies.period_end else None
    if period_end is None and data.subledger_controls:
        period_end = max(ctrl.as_of for ctrl in data.subledger_controls)
    if period_end is None:
        for rate in data.fx_rates:
            if rate.rate_type == "closing":
                try:
                    period_end = date.fromisoformat(rate.as_of)
                    break
                except ValueError:
                    continue
    if period_end is None and data.prior_year_equity:
        prior_end = max(row.as_of for row in data.prior_year_equity)
        period_end = date(prior_end.year + 1, prior_end.month, prior_end.day)
    if period_end is None:
        raise ValueError("Unable to determine reporting period end date from ingested data")

    # 3. Period start.
    period_start = policies.period_start if policies and policies.period_start else None
    if period_start is None and data.prior_year_equity:
        prior_end = max(row.as_of for row in data.prior_year_equity)
        period_start = prior_end + timedelta(days=1)
    if period_start is None:
        period_start = date(period_end.year, 1, 1)

    # 4. Period label.
    period_label = (
        (policies.period_label if policies else None)
        or data.adjustments_period
        or f"FY{period_end.year}"
    )

    # 5. Group name.
    group_name = policies.group_name if policies and policies.group_name else None
    if not group_name:
        if data.entities:
            first_word = data.entities[0].legal_name.split()[0]
            if all(e.legal_name.startswith(first_word) for e in data.entities):
                group_name = f"{first_word} Group"
            else:
                group_name = f"{data.entities[0].legal_name} Group"
        else:
            group_name = "Consolidated Group"

    return group_name, period_label, period_start, period_end, pres_ccy

_BS_LIABILITY_KEYWORDS = (
    "deferred income",
    "unearned revenue",
    "income tax payable",
    "payable",
    "creditors",
    "accrual",
    "term loan",
    "bank loan",
    "borrowings",
)
_BS_ASSET_KEYWORDS = (
    "accumulated depreciation",
    "plant and machinery",
    "receivable",
    "debtors",
    "prepayment",
    "prepaid",
    "inventory",
    "stock",
    "bank",
    "cash",
    "goodwill",
    "investment",
)
_BS_EQUITY_KEYWORDS = (
    "share capital",
    "retained earnings",
    "profit and loss reserve",
    "reserves and surplus",
    "translation reserve",
    "non-controlling interest",
)
_PL_REVENUE_KEYWORDS = ("sales", "revenue", "fee income")
_PL_EXPENSE_KEYWORDS = (
    "cost of sales",
    "purchases",
    "wages",
    "employee benefit",
    "rent",
    "overheads",
    "other expenses",
    "finance costs",
    "tax expense",
    "tax charge",
    "exchange differences",
    "management charges",
)


def _split_source_ref(source_ref: str) -> tuple[str, int | None]:
    """Split 'filename:L12' into ('filename', 12)."""
    if ":L" in source_ref:
        file_part, line_part = source_ref.rsplit(":L", 1)
        if line_part.isdigit():
            return file_part, int(line_part)
    return source_ref, None


def _strip_leading_zeros(code: str) -> str:
    """Normalize account code by stripping leading zeros (e.g. '0031' -> '31')."""
    stripped = code.lstrip("0")
    return stripped if stripped else "0"


def _resolve_code(
    code: str,
    exact_lookup: dict[str, object],
    normalized_lookup: dict[str, object],
) -> tuple[object | None, str | None, bool]:
    """Resolve an account code against exact then leading-zero-normalized lookup.

    Returns (matched_value, matched_key, used_normalization).
    """
    if code in exact_lookup:
        return exact_lookup[code], code, False
    norm = _strip_leading_zeros(code)
    if norm in normalized_lookup:
        matched_obj = normalized_lookup[norm]
        matched_key = getattr(matched_obj, "local_code", None) or getattr(matched_obj, "account_code", norm)
        return matched_obj, matched_key, True
    return None, None, False


def _expected_statement_from_name(
    local_name: str,
    local_code: str,
    entity_id: str,
    erp_system: str | None = None,
) -> tuple[str, str] | None:
    """Heuristically infer expected (statement, reason) from local account name/code."""
    name_lower = local_name.strip().lower()

    # Check specific multi-word phrases before generic ones.
    for kw in _BS_LIABILITY_KEYWORDS:
        if kw in name_lower:
            return "BS", f"account name '{local_name}' indicates a Balance Sheet liability ('{kw}')"
    for kw in _BS_EQUITY_KEYWORDS:
        if kw in name_lower:
            return "BS", f"account name '{local_name}' indicates a Balance Sheet equity item ('{kw}')"
    for kw in _BS_ASSET_KEYWORDS:
        if kw in name_lower:
            return "BS", f"account name '{local_name}' indicates a Balance Sheet asset ('{kw}')"
    for kw in _PL_EXPENSE_KEYWORDS:
        if kw in name_lower:
            return "PL", f"account name '{local_name}' indicates a P&L expense ('{kw}')"
    for kw in _PL_REVENUE_KEYWORDS:
        if kw in name_lower:
            return "PL", f"account name '{local_name}' indicates a P&L revenue item ('{kw}')"

    # Sage 50 numeric chart of accounts convention: 0xxx-3xxx = BS, 4xxx-9xxx = PL.
    if erp_system and erp_system.strip().lower() == "sage 50" and local_code.isdigit() and len(local_code) == 4:
        first_digit = local_code[0]
        if first_digit in {"0", "1", "2", "3"}:
            return "BS", f"{entity_id} Sage 50 code '{local_code}' is in BS range (0xxx-3xxx)"
        return "PL", f"{entity_id} Sage 50 code '{local_code}' is in PL range (4xxx-9xxx)"

    return None


def _has_fx_rate(fx_rates: list[FXRate], ccy_from: str, ccy_to: str, rate_type: str) -> bool:
    """Return True if a rate of exact rate_type exists directly or via triangulation."""
    if ccy_from == ccy_to:
        return True

    adjacency: dict[str, set[str]] = defaultdict(set)
    for rate in fx_rates:
        if rate.rate_type == rate_type:
            adjacency[rate.base_currency].add(rate.quote_currency)
            adjacency[rate.quote_currency].add(rate.base_currency)

    visited: set[str] = {ccy_from}
    queue: deque[str] = deque([ccy_from])
    while queue:
        curr = queue.popleft()
        if curr == ccy_to:
            return True
        for nxt in adjacency.get(curr, ()):
            if nxt not in visited:
                visited.add(nxt)
                queue.append(nxt)
    return False


def _detect_prompt_injection(text: str) -> str | None:
    """Return the matched pattern description if text contains prompt injection."""
    return detect_prompt_injection(text)


def _check_trial_balance_totals(data: IngestedData, issues: list[Issue]) -> None:
    """Check 1: Verify sum(signed_amount) == 0 for each entity's trial balance."""
    entity_ccy = {e.entity_id: e.functional_currency for e in data.entities}
    entity_tb = {e.entity_id: e.tb_file for e in data.entities}

    for entity_id, rows in data.trial_balances.items():
        total = sum((row.signed_amount for row in rows), Decimal("0"))
        if total != Decimal("0"):
            file_name = _split_source_ref(rows[0].source_ref)[0] if rows else entity_tb.get(entity_id, "")
            ccy = rows[0].functional_currency if rows else entity_ccy.get(entity_id)
            issues.append(
                Issue(
                    code="TB_IMBALANCE",
                    file=file_name,
                    line=None,
                    entity=entity_id,
                    amount_affected=abs(total),
                    currency=ccy,
                    action="blocked",
                    message=(
                        f"{entity_id} trial balance in {file_name} is out of balance by "
                        f"{total} {ccy or ''} (sum of signed_amount != 0)."
                    ),
                )
            )


def _check_account_mappings(
    data: IngestedData,
    coa_by_code: dict[str, GroupAccount],
    coa_norm: dict[str, GroupAccount],
    map_exact_by_entity: dict[str, dict[str, AccountMapping]],
    map_norm_by_entity: dict[str, dict[str, AccountMapping]],
    issues: list[Issue],
) -> None:
    """Check 3: Mapping completeness, group CoA validity, semantic checks, and leading-zero normalization."""
    coa_by_name = {acc.account_name.strip().lower(): acc for acc in data.group_coa}
    entity_ccy = {e.entity_id: e.functional_currency for e in data.entities}
    entity_erp = {e.entity_id: e.erp_system for e in data.entities}

    # Aggregate TB signed balances by (entity_id, local_code) for reporting impact on mapping issues.
    tb_balances: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    for entity_id, rows in data.trial_balances.items():
        for row in rows:
            tb_balances[(entity_id, row.local_code)] += row.signed_amount

    # 3a. Validate mapping tables (UK, IN).
    for entity_id, mappings in data.mappings.items():
        ccy = entity_ccy.get(entity_id)
        for mapping in mappings:
            map_file, map_line = _split_source_ref(mapping.source_ref)
            group_acc_obj, matched_group_code, used_norm = _resolve_code(
                mapping.group_code, coa_by_code, coa_norm
            )
            if group_acc_obj is None:
                issues.append(
                    Issue(
                        code="MISSING_MAPPING",
                        file=map_file,
                        line=map_line,
                        entity=entity_id,
                        amount_affected=abs(tb_balances.get((entity_id, mapping.local_code), Decimal("0"))) or None,
                        currency=ccy,
                        action="blocked",
                        message=(
                            f"{entity_id} mapping {mapping.local_code} ('{mapping.local_name}') points to "
                            f"non-existent group account '{mapping.group_code}'."
                        ),
                    )
                )
                continue

            group_acc: GroupAccount = group_acc_obj  # type: ignore[assignment]
            if used_norm:
                issues.append(
                    Issue(
                        code="ACCOUNT_CODE_NORMALIZED",
                        file=map_file,
                        line=map_line,
                        entity=entity_id,
                        amount_affected=None,
                        currency=ccy,
                        action="assumed",
                        message=(
                            f"Normalized group code '{mapping.group_code}' -> '{matched_group_code}' "
                            f"for {entity_id} mapping '{mapping.local_code}'."
                        ),
                    )
                )

            tb_bal = tb_balances.get((entity_id, mapping.local_code))
            amt_affected = abs(tb_bal) if tb_bal is not None and tb_bal != Decimal("0") else None

            # Semantic check 1: Exact name match to a different group account statement/type.
            exact_name_match = coa_by_name.get(mapping.local_name.strip().lower())
            if exact_name_match is not None and (
                exact_name_match.statement != group_acc.statement
                or exact_name_match.account_type != group_acc.account_type
            ):
                issues.append(
                    Issue(
                        code="MAPPING_TYPE_MISMATCH",
                        file=map_file,
                        line=map_line,
                        entity=entity_id,
                        amount_affected=amt_affected,
                        currency=ccy,
                        action="flagged",
                        message=(
                            f"{entity_id} local account {mapping.local_code} ('{mapping.local_name}') is mapped "
                            f"to {group_acc.account_code} ({group_acc.account_name}, {group_acc.statement}/"
                            f"{group_acc.account_type}), conflicting with group CoA account "
                            f"{exact_name_match.account_code} ({exact_name_match.statement}/"
                            f"{exact_name_match.account_type})."
                        ),
                    )
                )
                continue

            # Semantic check 2: Keyword / local code prefix vs mapped statement.
            inferred = _expected_statement_from_name(
                mapping.local_name,
                mapping.local_code,
                entity_id,
                erp_system=entity_erp.get(entity_id),
            )
            if inferred is not None:
                expected_stmt, reason = inferred
                if expected_stmt != group_acc.statement:
                    issues.append(
                        Issue(
                            code="MAPPING_TYPE_MISMATCH",
                            file=map_file,
                            line=map_line,
                            entity=entity_id,
                            amount_affected=amt_affected,
                            currency=ccy,
                            action="flagged",
                            message=(
                                f"{entity_id} local account {mapping.local_code} ('{mapping.local_name}') is mapped "
                                f"to {group_acc.account_code} ({group_acc.account_name}, {group_acc.statement}), "
                                f"but {reason}."
                            ),
                        )
                    )

    # 3b. Validate every TB row maps to a valid group CoA account.
    for entity_id, rows in data.trial_balances.items():
        for row in rows:
            row_file, row_line = _split_source_ref(row.source_ref)
            if entity_id in map_exact_by_entity:
                matched_map, matched_key, used_norm = _resolve_code(
                    row.local_code,
                    map_exact_by_entity[entity_id],
                    map_norm_by_entity[entity_id],
                )
                if matched_map is None:
                    issues.append(
                        Issue(
                            code="MISSING_MAPPING",
                            file=row_file,
                            line=row_line,
                            entity=entity_id,
                            amount_affected=abs(row.signed_amount),
                            currency=row.functional_currency,
                            action="blocked",
                            message=(
                                f"{entity_id} TB account {row.local_code} ('{row.local_name}') is missing "
                                f"from {entity_id} account mapping."
                            ),
                        )
                    )
                elif used_norm:
                    issues.append(
                        Issue(
                            code="ACCOUNT_CODE_NORMALIZED",
                            file=row_file,
                            line=row_line,
                            entity=entity_id,
                            amount_affected=None,
                            currency=row.functional_currency,
                            action="assumed",
                            message=(
                                f"Normalized {entity_id} TB account code '{row.local_code}' -> '{matched_key}' "
                                f"by stripping leading zeros."
                            ),
                        )
                    )
            else:
                # Entity uses group CoA codes directly (e.g. US).
                matched_coa, matched_key, used_norm = _resolve_code(row.local_code, coa_by_code, coa_norm)
                if matched_coa is None:
                    issues.append(
                        Issue(
                            code="MISSING_MAPPING",
                            file=row_file,
                            line=row_line,
                            entity=entity_id,
                            amount_affected=abs(row.signed_amount),
                            currency=row.functional_currency,
                            action="blocked",
                            message=(
                                f"{entity_id} TB account {row.local_code} ('{row.local_name}') does not exist "
                                f"in group_coa.csv."
                            ),
                        )
                    )
                elif used_norm:
                    issues.append(
                        Issue(
                            code="ACCOUNT_CODE_NORMALIZED",
                            file=row_file,
                            line=row_line,
                            entity=entity_id,
                            amount_affected=None,
                            currency=row.functional_currency,
                            action="assumed",
                            message=(
                                f"Normalized {entity_id} TB account code '{row.local_code}' -> '{matched_key}' "
                                f"by stripping leading zeros."
                            ),
                        )
                    )


def _check_subledger_controls(
    data: IngestedData,
    coa_by_code: dict[str, GroupAccount],
    coa_norm: dict[str, GroupAccount],
    map_exact_by_entity: dict[str, dict[str, AccountMapping]],
    map_norm_by_entity: dict[str, dict[str, AccountMapping]],
    issues: list[Issue],
) -> None:
    """Check 2: Reconcile subledger_controls.csv AR/AP totals against mapped 1200/2100 TB balances."""
    # Map (entity_id, group_code) -> (sum of signed_amount, list of source_refs)
    grouped_tb: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    grouped_refs: dict[tuple[str, str], list[str]] = defaultdict(list)

    for entity_id, rows in data.trial_balances.items():
        for row in rows:
            group_code: str | None = None
            if entity_id in map_exact_by_entity:
                matched_map, _, _ = _resolve_code(
                    row.local_code, map_exact_by_entity[entity_id], map_norm_by_entity[entity_id]
                )
                if matched_map is not None:
                    mapping: AccountMapping = matched_map  # type: ignore[assignment]
                    coa_obj, _, _ = _resolve_code(mapping.group_code, coa_by_code, coa_norm)
                    if coa_obj is not None:
                        group_code = coa_obj.account_code  # type: ignore[attr-defined]
            else:
                coa_obj, _, _ = _resolve_code(row.local_code, coa_by_code, coa_norm)
                if coa_obj is not None:
                    group_code = coa_obj.account_code  # type: ignore[attr-defined]

            if group_code is not None:
                grouped_tb[(entity_id, group_code)] += row.signed_amount
                grouped_refs[(entity_id, group_code)].append(row.source_ref)

    receivable_code = next(
        (
            acc.account_code
            for acc in data.group_coa
            if acc.account_type == "Asset"
            and "receivable" in acc.account_name.lower()
            and "intercompany" not in acc.account_name.lower()
        ),
        None,
    )
    payable_code = next(
        (
            acc.account_code
            for acc in data.group_coa
            if acc.account_type == "Liability"
            and "payable" in acc.account_name.lower()
            and "intercompany" not in acc.account_name.lower()
            and "tax" not in acc.account_name.lower()
        ),
        None,
    )

    for ctrl in data.subledger_controls:
        ledger_lower = ctrl.ledger.lower()
        if "receivable" in ledger_lower and receivable_code is not None:
            target_group_code = receivable_code
        elif "payable" in ledger_lower and payable_code is not None:
            target_group_code = payable_code
        else:
            continue

        group_acc = coa_by_code.get(target_group_code)
        tb_signed = grouped_tb.get((ctrl.entity_id, target_group_code), Decimal("0"))
        if group_acc is not None and group_acc.normal_balance == "Credit":
            tb_normal_balance = -tb_signed
        else:
            tb_normal_balance = tb_signed

        if tb_normal_balance != ctrl.control_total:
            variance = abs(tb_normal_balance - ctrl.control_total)
            ctrl_file, ctrl_line = _split_source_ref(ctrl.source_ref)
            tb_refs = ", ".join(grouped_refs.get((ctrl.entity_id, target_group_code), [])) or "none"
            issues.append(
                Issue(
                    code="SUBLEDGER_MISMATCH",
                    file=ctrl_file,
                    line=ctrl_line,
                    entity=ctrl.entity_id,
                    amount_affected=variance,
                    currency=ctrl.currency,
                    action="flagged",
                    message=(
                        f"{ctrl.entity_id} {ctrl.ledger} subledger control ({ctrl.control_total} {ctrl.currency} "
                        f"at {ctrl.source_ref}) disagrees with TB mapped group account {target_group_code} "
                        f"({tb_normal_balance} {ctrl.currency} at {tb_refs}) by {variance} {ctrl.currency}."
                    ),
                )
            )


def _check_entity_tb_vs_monthly_pl(
    data: IngestedData,
    coa_by_code: dict[str, GroupAccount],
    coa_norm: dict[str, GroupAccount],
    map_exact_by_entity: dict[str, dict[str, AccountMapping]],
    map_norm_by_entity: dict[str, dict[str, AccountMapping]],
    issues: list[Issue],
) -> None:
    """Check 4: Compare summed monthly P&L rows by ledger_code against entity TB YTD P&L balances."""
    if not data.in_pl_monthly:
        return

    entity_by_id = {e.entity_id: e for e in data.entities}
    rows_by_entity: dict[str, list] = defaultdict(list)
    for row in data.in_pl_monthly:
        rows_by_entity[row.entity_id].append(row)

    for entity_id, monthly_rows in rows_by_entity.items():
        ent = entity_by_id.get(entity_id)
        ccy = ent.functional_currency if ent else None
        ent_label = ent.legal_name if ent else entity_id
        monthly_filename = _split_source_ref(monthly_rows[0].source_ref)[0]

        monthly_totals: dict[str, Decimal] = defaultdict(Decimal)
        monthly_refs: dict[str, list[str]] = defaultdict(list)
        for row in monthly_rows:
            monthly_totals[row.ledger_code] += row.signed_amount
            monthly_refs[row.ledger_code].append(row.source_ref)

        tb_by_code: dict[str, LedgerRow] = {}
        pl_codes: list[str] = []
        for row in data.trial_balances.get(entity_id, []):
            tb_by_code[row.local_code] = row
            if entity_id in map_exact_by_entity:
                matched_map, _, _ = _resolve_code(
                    row.local_code,
                    map_exact_by_entity[entity_id],
                    map_norm_by_entity[entity_id],
                )
                if matched_map is not None:
                    mapping: AccountMapping = matched_map  # type: ignore[assignment]
                    coa_obj, _, _ = _resolve_code(mapping.group_code, coa_by_code, coa_norm)
                    if coa_obj is not None and coa_obj.statement == "PL":  # type: ignore[attr-defined]
                        pl_codes.append(row.local_code)
            else:
                coa_obj, _, _ = _resolve_code(row.local_code, coa_by_code, coa_norm)
                if coa_obj is not None and coa_obj.statement == "PL":  # type: ignore[attr-defined]
                    pl_codes.append(row.local_code)

        # Preserve deterministic order across TB P&L accounts and any extra monthly P&L codes.
        all_codes: list[str] = list(dict.fromkeys([*pl_codes, *monthly_totals.keys()]))
        for code in all_codes:
            tb_row = tb_by_code.get(code)
            tb_val = tb_row.signed_amount if tb_row is not None else Decimal("0")
            monthly_val = monthly_totals.get(code, Decimal("0"))
            if tb_val != monthly_val:
                variance = abs(tb_val - monthly_val)
                ref = tb_row.source_ref if tb_row is not None else monthly_refs[code][0]
                ref_file, ref_line = _split_source_ref(ref)
                issues.append(
                    Issue(
                        code="TB_MONTHLY_MISMATCH",
                        file=ref_file,
                        line=ref_line,
                        entity=entity_id,
                        amount_affected=variance,
                        currency=ccy,
                        action="flagged",
                        message=(
                            f"{ent_label} ({entity_id}) P&L account {code} TB YTD balance "
                            f"({tb_val} {ccy or ''}) disagrees with sum of {monthly_filename} "
                            f"({monthly_val} {ccy or ''}) by {variance} {ccy or ''}."
                        ),
                    )
                )


def _check_fx_rates(
    data: IngestedData,
    issues: list[Issue],
    *,
    period_start: date,
    period_end: date,
    presentation_currency: str,
) -> None:
    """Check 5: Verify required closing and translation rates exist without fallback."""
    # 5a. Foreign-currency monetary items inside entity books require exact closing rate.
    for entity_id, rows in data.trial_balances.items():
        for row in rows:
            if row.txn_currency is not None and row.txn_currency != row.functional_currency:
                if not _has_fx_rate(data.fx_rates, row.functional_currency, row.txn_currency, "closing"):
                    row_file, row_line = _split_source_ref(row.source_ref)
                    amt = abs(row.txn_amount) if row.txn_amount is not None else abs(row.signed_amount)
                    ccy = row.txn_currency if row.txn_amount is not None else row.functional_currency
                    issues.append(
                        Issue(
                            code="MISSING_FX_RATE",
                            file=row_file,
                            line=row_line,
                            entity=entity_id,
                            amount_affected=amt,
                            currency=ccy,
                            action="blocked",
                            message=(
                                f"Missing closing FX rate for {row.functional_currency}/{row.txn_currency} "
                                f"in fx_rates.csv required to retranslate {entity_id} account {row.local_code} "
                                f"('{row.local_name}', {amt} {ccy}); fallback to opening/average is prohibited."
                            ),
                        )
                    )

    # 5b. Entity translation rates into presentation currency.
    for entity in data.entities:
        if entity.functional_currency == presentation_currency:
            continue
        required_types = ["closing"]
        if entity.acquisition_date is not None and period_start <= entity.acquisition_date <= period_end:
            required_types.extend(["h2_average", "spot"])
        else:
            required_types.append("average")

        for rate_type in required_types:
            if not _has_fx_rate(data.fx_rates, presentation_currency, entity.functional_currency, rate_type):
                ent_file, ent_line = _split_source_ref(entity.source_ref)
                issues.append(
                    Issue(
                        code="MISSING_FX_RATE",
                        file=ent_file,
                        line=ent_line,
                        entity=entity.entity_id,
                        amount_affected=None,
                        currency=entity.functional_currency,
                        action="blocked",
                        message=(
                            f"Missing {rate_type} FX rate for {presentation_currency}/{entity.functional_currency} "
                            f"in fx_rates.csv required to translate entity {entity.entity_id}."
                        ),
                    )
                )


def _check_intercompany(data: IngestedData, issues: list[Issue]) -> None:
    """Check 6: Reconcile intercompany.csv rows across counterparty pairs by doc_ref."""
    grouped: dict[tuple[tuple[str, str], str], list[tuple[str, object]]] = defaultdict(list)
    for row in data.intercompany:
        pair = tuple(sorted((row.reporting_entity, row.counterparty)))
        grouped[(pair, row.doc_ref)].append((row.reporting_entity, row))  # type: ignore[arg-type]

    for (_pair, doc_ref), entries in grouped.items():
        reporting_sides = {rep for rep, _ in entries}
        if len(reporting_sides) < 2:
            for _rep, row_obj in entries:
                row = row_obj  # IntercompanyRow
                row_file, row_line = _split_source_ref(row.source_ref)  # type: ignore[attr-defined]
                issues.append(
                    Issue(
                        code="IC_IN_TRANSIT",
                        file=row_file,
                        line=row_line,
                        entity=row.reporting_entity,  # type: ignore[attr-defined]
                        amount_affected=row.doc_amount,  # type: ignore[attr-defined]
                        currency=row.doc_currency,  # type: ignore[attr-defined]
                        action="flagged",
                        message=(
                            f"Intercompany invoice {doc_ref} ({row.doc_amount} {row.doc_currency}) "  # type: ignore[attr-defined]
                            f"reported by {row.reporting_entity} against {row.counterparty} "  # type: ignore[attr-defined]
                            f"has no matching counterparty record from {row.counterparty} (in-transit item)."  # type: ignore[attr-defined]
                        ),
                    )
                )
        else:
            # Verify document currency and amount match across both sides.
            doc_sigs = {(r.doc_currency, r.doc_amount) for _rep, r in entries}  # type: ignore[attr-defined]
            if len(doc_sigs) > 1:
                first_row = entries[0][1]
                row_file, row_line = _split_source_ref(first_row.source_ref)  # type: ignore[attr-defined]
                amounts = [r.doc_amount for _rep, r in entries]  # type: ignore[attr-defined]
                diff = abs(max(amounts) - min(amounts))
                issues.append(
                    Issue(
                        code="IC_AMOUNT_MISMATCH",
                        file=row_file,
                        line=row_line,
                        entity=first_row.reporting_entity,  # type: ignore[attr-defined]
                        amount_affected=diff,
                        currency=first_row.doc_currency,  # type: ignore[attr-defined]
                        action="flagged",
                        message=(
                            f"Intercompany invoice {doc_ref} has conflicting document amounts/currencies "
                            f"between counterparties: {sorted((r.reporting_entity, r.doc_currency, str(r.doc_amount)) for _, r in entries)}."  # type: ignore[attr-defined]
                        ),
                    )
                )


def _check_journals(
    data: IngestedData,
    coa_by_code: dict[str, GroupAccount],
    coa_norm: dict[str, GroupAccount],
    map_exact_by_entity: dict[str, dict[str, AccountMapping]],
    map_norm_by_entity: dict[str, dict[str, AccountMapping]],
    issues: list[Issue],
    *,
    period_label: str,
    period_start: date,
    period_end: date,
) -> None:
    """Check 7: Deterministic Journal Gate (Stage A) on adjustments.json."""
    entity_ccy = {e.entity_id: e.functional_currency for e in data.entities}

    for entry in data.adjustments:
        entry_file, entry_line = _split_source_ref(entry.source_ref)
        ccy = entity_ccy.get(entry.entity)

        # 7a. Prompt-injection scan across all entry and line text fields.
        for finding in scan_journal_entry_security(entry):
            f_file, f_line = (
                _split_source_ref(finding.source_ref)
                if finding.source_ref
                else (entry_file, entry_line)
            )
            field_label = "line memo" if finding.field.endswith(".line memo") else finding.field
            issues.append(
                Issue(
                    code="PROMPT_INJECTION_DETECTED",
                    file=f_file,
                    line=f_line,
                    entity=entry.entity,
                    amount_affected=None,
                    currency=ccy,
                    action="flagged",
                    message=(
                        f"Prompt-injection attempt detected in journal entry {entry.id} {field_label} "
                        f"(matched '{finding.matched_text}'); entry quarantined from LLM review and "
                        "all deterministic checks remain enforced."
                    ),
                )
            )

        # 7b. Balance check: sum(debit) == sum(credit) (never bypassed by text fields).
        total_debit = sum((line.debit for line in entry.lines), Decimal("0"))
        total_credit = sum((line.credit for line in entry.lines), Decimal("0"))
        if total_debit != total_credit:
            diff = abs(total_debit - total_credit)
            issues.append(
                Issue(
                    code="JOURNAL_UNBALANCED",
                    file=entry_file,
                    line=entry_line,
                    entity=entry.entity,
                    amount_affected=diff,
                    currency=ccy,
                    action="blocked",
                    message=(
                        f"Journal entry {entry.id} ({entry.entity}) is unbalanced: "
                        f"total debit {total_debit} != total credit {total_credit} "
                        f"(difference {diff} {ccy or ''})."
                    ),
                )
            )

        # 7c. Period cutoff check.
        if not (period_start <= entry.date <= period_end):
            entry_amt = max(total_debit, total_credit)
            issues.append(
                Issue(
                    code="JOURNAL_OUT_OF_PERIOD",
                    file=entry_file,
                    line=entry_line,
                    entity=entry.entity,
                    amount_affected=entry_amt,
                    currency=ccy,
                    action="blocked",
                    message=(
                        f"Journal entry {entry.id} ({entry.entity}) has date {entry.date.isoformat()} "
                        f"outside {period_label} period ({period_start.isoformat()} to {period_end.isoformat()})."
                    ),
                )
            )

        # 7d. Account existence / mapping check (with leading-zero normalization).
        for line in entry.lines:
            l_file, l_line = _split_source_ref(line.source_ref) if line.source_ref else (entry_file, entry_line)
            line_amt = line.debit if line.debit != Decimal("0") else line.credit

            if entry.entity in map_exact_by_entity:
                matched_map, matched_key, used_norm = _resolve_code(
                    line.account,
                    map_exact_by_entity[entry.entity],
                    map_norm_by_entity[entry.entity],
                )
                if matched_map is None:
                    issues.append(
                        Issue(
                            code="MISSING_MAPPING",
                            file=l_file,
                            line=l_line,
                            entity=entry.entity,
                            amount_affected=line_amt,
                            currency=ccy,
                            action="blocked",
                            message=(
                                f"Journal entry {entry.id} ({entry.entity}) references unmapped local "
                                f"account '{line.account}'."
                            ),
                        )
                    )
                    continue

                if used_norm:
                    issues.append(
                        Issue(
                            code="ACCOUNT_CODE_NORMALIZED",
                            file=l_file,
                            line=l_line,
                            entity=entry.entity,
                            amount_affected=None,
                            currency=ccy,
                            action="assumed",
                            message=(
                                f"Normalized journal entry {entry.id} ({entry.entity}) account "
                                f"'{line.account}' -> '{matched_key}'."
                            ),
                        )
                    )

                mapping: AccountMapping = matched_map  # type: ignore[assignment]
                coa_obj, _, _ = _resolve_code(mapping.group_code, coa_by_code, coa_norm)
                if coa_obj is None:
                    issues.append(
                        Issue(
                            code="MISSING_MAPPING",
                            file=l_file,
                            line=l_line,
                            entity=entry.entity,
                            amount_affected=line_amt,
                            currency=ccy,
                            action="blocked",
                            message=(
                                f"Journal entry {entry.id} ({entry.entity}) account '{line.account}' maps to "
                                f"non-existent group account '{mapping.group_code}'."
                            ),
                        )
                    )
            else:
                coa_obj, matched_key, used_norm = _resolve_code(line.account, coa_by_code, coa_norm)
                if coa_obj is None:
                    issues.append(
                        Issue(
                            code="MISSING_MAPPING",
                            file=l_file,
                            line=l_line,
                            entity=entry.entity,
                            amount_affected=line_amt,
                            currency=ccy,
                            action="blocked",
                            message=(
                                f"Journal entry {entry.id} ({entry.entity}) references unknown group "
                                f"account '{line.account}'."
                            ),
                        )
                    )
                elif used_norm:
                    issues.append(
                        Issue(
                            code="ACCOUNT_CODE_NORMALIZED",
                            file=l_file,
                            line=l_line,
                            entity=entry.entity,
                            amount_affected=None,
                            currency=ccy,
                            action="assumed",
                            message=(
                                f"Normalized journal entry {entry.id} ({entry.entity}) account "
                                f"'{line.account}' -> '{matched_key}'."
                            ),
                        )
                    )


def run_inspector(data: IngestedData) -> list[Issue]:
    """Run all deterministic hard validation checks on ingested consolidation data."""
    issues: list[Issue] = []
    _, period_label, period_start, period_end, pres_ccy = resolve_consolidation_context(data)

    coa_by_code = {acc.account_code: acc for acc in data.group_coa}
    coa_norm = {_strip_leading_zeros(acc.account_code): acc for acc in data.group_coa}

    map_exact_by_entity: dict[str, dict[str, AccountMapping]] = {}
    map_norm_by_entity: dict[str, dict[str, AccountMapping]] = {}
    for entity_id, mappings in data.mappings.items():
        map_exact_by_entity[entity_id] = {m.local_code: m for m in mappings}
        map_norm_by_entity[entity_id] = {_strip_leading_zeros(m.local_code): m for m in mappings}

    _check_trial_balance_totals(data, issues)
    _check_subledger_controls(data, coa_by_code, coa_norm, map_exact_by_entity, map_norm_by_entity, issues)
    _check_account_mappings(data, coa_by_code, coa_norm, map_exact_by_entity, map_norm_by_entity, issues)
    _check_entity_tb_vs_monthly_pl(data, coa_by_code, coa_norm, map_exact_by_entity, map_norm_by_entity, issues)
    _check_fx_rates(
        data,
        issues,
        period_start=period_start,
        period_end=period_end,
        presentation_currency=pres_ccy,
    )
    _check_intercompany(data, issues)
    _check_journals(
        data,
        coa_by_code,
        coa_norm,
        map_exact_by_entity,
        map_norm_by_entity,
        issues,
        period_label=period_label,
        period_start=period_start,
        period_end=period_end,
    )

    return issues


def write_issues(issues: list[Issue], output_path: Path = Path("output/issues.json")) -> Path:
    """Serialize validation issues cleanly to JSON without float precision loss."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = [issue.model_dump(mode="json") for issue in issues]
    output_path.write_text(json.dumps(serialized, indent=2) + "\n", encoding="utf-8")
    return output_path
