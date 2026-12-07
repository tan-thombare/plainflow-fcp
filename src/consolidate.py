"""Deterministic financial consolidation engine (Part 2: The Calculator)."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
import re

from src.fx import FXResolver
from src.models import (
    AccountMapping,
    ConsolidatedTBRow,
    ConsolidationMetadata,
    ConsolidationResult,
    EliminationLine,
    Entity,
    EquityBridge,
    GroupAccount,
    IngestedData,
    IntercompanyDifferenceBreakdown,
    IntercompanyRow,
    Issue,
    JournalEntry,
    JournalSummary,
    RejectedJournalInfo,
    SgdBankStatus,
    UnvaluedFXItem,
)
from src.validate import resolve_consolidation_context


@dataclass(frozen=True)
class _CoARoles:
    """Canonical group account codes resolved dynamically from group_coa.csv and policies."""

    fx_gain_loss: str
    translation_reserve: str
    share_capital: str
    retained_earnings: str
    nci: str
    goodwill: str
    ic_receivable: str
    ic_payable: str
    ic_revenue: str
    ic_expense: str
    investments: list[GroupAccount]


def _strip_leading_zeros(code: str) -> str:
    """Normalize account code by stripping leading zeros (e.g. '0031' -> '31')."""
    stripped = code.lstrip("0")
    return stripped if stripped else "0"


def _dedupe_preserve_order(items: list[str]) -> list[str]:
    """Return unique strings preserving first-seen order."""
    return list(dict.fromkeys(items))


def _split_source_ref(source_ref: str) -> tuple[str, int | None]:
    """Split 'filename:L12' into ('filename', 12)."""
    if ":L" in source_ref:
        file_part, line_part = source_ref.rsplit(":L", 1)
        if line_part.isdigit():
            return file_part, int(line_part)
    return source_ref, None


def _has_issue(
    issues: list[Issue],
    *,
    code: str,
    entity: str | None = None,
    file: str | None = None,
    line: int | None = None,
) -> bool:
    """Return True if an equivalent issue is already present in issues."""
    for issue in issues:
        if issue.code != code:
            continue
        if entity is not None and issue.entity != entity:
            continue
        if file is not None and issue.file != file:
            continue
        if line is not None and issue.line != line:
            continue
        return True
    return False


def _find_coa_code(
    group_coa: list[GroupAccount],
    *,
    account_type: str,
    include_keywords: tuple[str, ...],
    exclude_keywords: tuple[str, ...] = (),
) -> str:
    """Find a unique group account code by account_type and name keywords."""
    for acc in group_coa:
        if acc.account_type != account_type:
            continue
        name = acc.account_name.lower()
        if all(kw in name for kw in include_keywords) and not any(kw in name for kw in exclude_keywords):
            return acc.account_code
    raise ValueError(
        f"Unable to locate {account_type} group account matching {include_keywords} in group_coa.csv"
    )


def _resolve_coa_roles(data: IngestedData, coa_by_code: dict[str, GroupAccount]) -> _CoARoles:
    """Resolve functional accounting roles from group_coa.csv and group_policies.md."""
    coa = data.group_coa
    policies = data.group_policies

    fx_gain_loss = (
        policies.fx_gain_loss_account
        if policies and policies.fx_gain_loss_account and policies.fx_gain_loss_account in coa_by_code
        else _find_coa_code(coa, account_type="Expense", include_keywords=("exchange",))
    )
    translation_reserve = (
        policies.translation_reserve_account
        if policies and policies.translation_reserve_account and policies.translation_reserve_account in coa_by_code
        else _find_coa_code(coa, account_type="Equity", include_keywords=("translation",))
    )
    share_capital = _find_coa_code(coa, account_type="Equity", include_keywords=("share capital",))
    retained_earnings = _find_coa_code(coa, account_type="Equity", include_keywords=("retained earnings",))
    nci = _find_coa_code(coa, account_type="Equity", include_keywords=("non-controlling",))
    goodwill = _find_coa_code(coa, account_type="Asset", include_keywords=("goodwill",))
    ic_receivable = _find_coa_code(coa, account_type="Asset", include_keywords=("intercompany", "receivable"))
    ic_payable = _find_coa_code(coa, account_type="Liability", include_keywords=("intercompany", "payable"))
    ic_revenue = _find_coa_code(coa, account_type="Revenue", include_keywords=("intercompany",))
    ic_expense = _find_coa_code(coa, account_type="Expense", include_keywords=("intercompany",))
    investments = [
        acc
        for acc in coa
        if acc.account_type == "Asset" and "investment" in acc.account_name.lower()
    ]

    return _CoARoles(
        fx_gain_loss=fx_gain_loss,
        translation_reserve=translation_reserve,
        share_capital=share_capital,
        retained_earnings=retained_earnings,
        nci=nci,
        goodwill=goodwill,
        ic_receivable=ic_receivable,
        ic_payable=ic_payable,
        ic_revenue=ic_revenue,
        ic_expense=ic_expense,
        investments=investments,
    )


def _derive_mapping_overrides(
    data: IngestedData,
    coa_by_code: dict[str, GroupAccount],
    coa_norm: dict[str, GroupAccount],
) -> dict[tuple[str, str], str]:
    """Automatically resolve local-to-group mapping type mismatches using exact CoA name matches."""
    coa_by_name = {acc.account_name.strip().lower(): acc for acc in data.group_coa}
    overrides: dict[tuple[str, str], str] = {}
    for entity_id, mappings in data.mappings.items():
        for mapping in mappings:
            mapped_acc = coa_by_code.get(mapping.group_code) or coa_norm.get(_strip_leading_zeros(mapping.group_code))
            if mapped_acc is None:
                continue
            exact_name_match = coa_by_name.get(mapping.local_name.strip().lower())
            if exact_name_match is not None and (
                exact_name_match.statement != mapped_acc.statement
                or exact_name_match.account_type != mapped_acc.account_type
            ):
                overrides[(entity_id, mapping.local_code)] = exact_name_match.account_code
    return overrides


def filter_stage_a_approved_journals(
    data: IngestedData,
    issues: list[Issue],
) -> list[JournalEntry]:
    """Return journals from data.adjustments that are not blocked by Stage A validation."""
    blocked_lines: set[int] = set()
    blocked_ids: set[str] = set()
    for issue in issues:
        if issue.file == "adjustments.json" and issue.action == "blocked":
            if issue.line is not None:
                blocked_lines.add(issue.line)
            else:
                for entry in data.adjustments:
                    if re.search(rf"\b{re.escape(entry.id)}\b", issue.message):
                        blocked_ids.add(entry.id)

    approved: list[JournalEntry] = []
    for entry in data.adjustments:
        _, entry_line = _split_source_ref(entry.source_ref)
        line_refs = {
            _split_source_ref(ln.source_ref)[1]
            for ln in entry.lines
            if ln.source_ref is not None
        }
        if entry.id in blocked_ids or (entry_line in blocked_lines) or bool(line_refs & blocked_lines):
            continue
        approved.append(entry)
    return approved


def _resolve_group_code(
    entity_id: str,
    local_code: str,
    coa_by_code: dict[str, GroupAccount],
    coa_norm: dict[str, GroupAccount],
    map_exact_by_entity: dict[str, dict[str, AccountMapping]],
    map_norm_by_entity: dict[str, dict[str, AccountMapping]],
    mapping_overrides: dict[tuple[str, str], str],
    issues: list[Issue],
    source_ref: str,
    amount_affected: Decimal | None = None,
    currency: str | None = None,
) -> str:
    """Resolve an entity local account code to a canonical GroupAccount code."""
    override_key = (entity_id, local_code)
    if override_key in mapping_overrides:
        target_code = mapping_overrides[override_key]
        if target_code not in coa_by_code:
            raise ValueError(f"Mapping override target '{target_code}' does not exist in group_coa.csv")
        return target_code

    if entity_id in map_exact_by_entity:
        exact_map = map_exact_by_entity[entity_id]
        norm_map = map_norm_by_entity[entity_id]
        mapping = exact_map.get(local_code)
        if mapping is None:
            norm_local = _strip_leading_zeros(local_code)
            mapping = norm_map.get(norm_local)
            if mapping is None:
                raise ValueError(f"Unmapped {entity_id} local account '{local_code}' ({source_ref})")
            src_file, src_line = _split_source_ref(source_ref)
            if not _has_issue(issues, code="ACCOUNT_CODE_NORMALIZED", entity=entity_id, file=src_file, line=src_line):
                issues.append(
                    Issue(
                        code="ACCOUNT_CODE_NORMALIZED",
                        file=src_file,
                        line=src_line,
                        entity=entity_id,
                        amount_affected=abs(amount_affected) if amount_affected else None,
                        currency=currency,
                        action="assumed",
                        message=(
                            f"Normalized {entity_id} account code '{local_code}' -> '{mapping.local_code}' "
                            f"by stripping leading zeros."
                        ),
                    )
                )
        # Re-check override on matched local_code (in case of leading-zero input).
        if (entity_id, mapping.local_code) in mapping_overrides:
            return mapping_overrides[(entity_id, mapping.local_code)]

        group_code = mapping.group_code
    else:
        group_code = local_code

    if group_code in coa_by_code:
        return group_code
    norm_group = _strip_leading_zeros(group_code)
    if norm_group in coa_norm:
        resolved = coa_norm[norm_group].account_code
        src_file, src_line = _split_source_ref(source_ref)
        if not _has_issue(issues, code="ACCOUNT_CODE_NORMALIZED", entity=entity_id, file=src_file, line=src_line):
            issues.append(
                Issue(
                    code="ACCOUNT_CODE_NORMALIZED",
                    file=src_file,
                    line=src_line,
                    entity=entity_id,
                    amount_affected=None,
                    currency=currency,
                    action="assumed",
                    message=f"Normalized group account code '{group_code}' -> '{resolved}'.",
                )
            )
        return resolved

    raise ValueError(f"Unknown group account code '{group_code}' for {entity_id} account '{local_code}'")


def _build_journal_summary(
    data: IngestedData,
    approved_journals: list[JournalEntry],
    issues: list[Issue],
    *,
    journal_counts: dict[str, int] | None = None,
) -> JournalSummary:
    """Summarize posted, rejected, and held manual journals with reasons."""
    approved_ids = [entry.id for entry in approved_journals]
    approved_set = set(approved_ids)

    rejected: list[RejectedJournalInfo] = []
    held: list[RejectedJournalInfo] = []
    held_ids: list[str] = []

    for entry in data.adjustments:
        if entry.id in approved_set:
            continue
        _, entry_line = _split_source_ref(entry.source_ref)
        line_nums = {
            _split_source_ref(ln.source_ref)[1]
            for ln in entry.lines
            if ln.source_ref is not None
        }
        matching_issues = [
            issue
            for issue in issues
            if issue.file == "adjustments.json"
            and (
                (issue.line is not None and (issue.line == entry_line or issue.line in line_nums))
                or (issue.line is None and re.search(rf"\b{re.escape(entry.id)}\b", issue.message))
            )
        ]
        reasons = [issue.message for issue in matching_issues]
        has_blocked = any(issue.action == "blocked" for issue in matching_issues)
        has_held_flag = any(
            issue.code in {"JOURNAL_HELD_FOR_REVIEW", "LLM_REVIEW_FAILED", "GUARDRAIL_PROMPT_ATTACK_BLOCKED"}
            for issue in matching_issues
        ) or (not has_blocked and journal_counts is not None and journal_counts.get("held_for_review", 0) > 0)

        if not reasons:
            if has_held_flag:
                llm_fail_msgs = [
                    i.message
                    for i in issues
                    if i.code in {"LLM_REVIEW_FAILED", "GUARDRAIL_PROMPT_ATTACK_BLOCKED"}
                ]
                reasons = llm_fail_msgs or ["Held for semantic review."]
            else:
                reasons = ["Excluded from approved_journals list."]

        info = RejectedJournalInfo(id=entry.id, entity=entry.entity, reasons=reasons)
        if has_held_flag and not has_blocked:
            held.append(info)
            held_ids.append(entry.id)
        else:
            rejected.append(info)

    posted_count = (
        journal_counts["posted"]
        if journal_counts is not None and "posted" in journal_counts
        else len(approved_ids)
    )
    rejected_count = (
        journal_counts["rejected"]
        if journal_counts is not None and "rejected" in journal_counts
        else len(rejected)
    )
    held_count = (
        journal_counts["held_for_review"]
        if journal_counts is not None and "held_for_review" in journal_counts
        else len(held)
    )

    return JournalSummary(
        approved_count=len(approved_ids),
        approved_ids=approved_ids,
        rejected_count=rejected_count,
        rejected=rejected,
        posted=posted_count,
        held_for_review=held_count,
        held_for_review_ids=held_ids,
        held=held,
    )


def _match_investment_account_to_subsidiary(
    subsidiary: Entity,
    investments: list[GroupAccount],
    assigned_codes: set[str],
) -> GroupAccount:
    """Match a subsidiary entity to its investment account in the parent's chart of accounts."""
    sub_tokens = {
        tok.lower()
        for tok in (subsidiary.country, *subsidiary.legal_name.split(), subsidiary.entity_id)
        if len(tok) >= 2
    }
    for inv in investments:
        if inv.account_code in assigned_codes:
            continue
        inv_name_lower = inv.account_name.lower()
        if any(tok in inv_name_lower for tok in sub_tokens):
            return inv

    for inv in investments:
        if inv.account_code not in assigned_codes:
            return inv

    raise ValueError(f"No investment account found for subsidiary {subsidiary.entity_id}")


def _format_rate_value(fx: FXResolver, base: str, quote: str, rate_type: str) -> str:
    """Return human-readable FX rate description for breakdown notes."""
    rate, _, rate_objs = fx.get_rate_object_with_sources(base, quote, rate_type)
    if rate is None:
        return "N/A"
    if len(rate_objs) == 1:
        return f"{rate_objs[0].rate} ({rate_objs[0].as_of})"
    return str(rate)


def consolidate(
    data: IngestedData,
    approved_journals: list[JournalEntry],
    issues: list[Issue],
    *,
    journal_counts: dict[str, int] | None = None,
    mapping_overrides: dict[tuple[str, str], str] | None = None,
    india_consideration_inr: Decimal | None = None,
) -> ConsolidationResult:
    """Run deterministic FX, IC elimination, acquisition accounting, and consolidation."""
    group_name, period_label, period_start, period_end, pres_ccy = resolve_consolidation_context(data)

    coa_by_code: dict[str, GroupAccount] = {acc.account_code: acc for acc in data.group_coa}
    coa_norm: dict[str, GroupAccount] = {_strip_leading_zeros(acc.account_code): acc for acc in data.group_coa}
    roles = _resolve_coa_roles(data, coa_by_code)

    overrides = (
        _derive_mapping_overrides(data, coa_by_code, coa_norm)
        if mapping_overrides is None
        else dict(mapping_overrides)
    )
    fx = FXResolver(data.fx_rates, presentation_currency=pres_ccy)

    entity_by_id = {ent.entity_id: ent for ent in data.entities}
    entity_ids = [ent.entity_id for ent in data.entities]

    map_exact_by_entity: dict[str, dict[str, AccountMapping]] = {}
    map_norm_by_entity: dict[str, dict[str, AccountMapping]] = {}
    for entity_id, mappings in data.mappings.items():
        map_exact_by_entity[entity_id] = {m.local_code: m for m in mappings}
        map_norm_by_entity[entity_id] = {_strip_leading_zeros(m.local_code): m for m in mappings}

    # Log any active mapping overrides as action="assumed".
    for (ent_id, local_code), target_group in overrides.items():
        mapping_obj = map_exact_by_entity.get(ent_id, {}).get(local_code)
        if mapping_obj is not None and mapping_obj.group_code != target_group:
            map_file, map_line = _split_source_ref(mapping_obj.source_ref)
            if not _has_issue(issues, code="MAPPING_OVERRIDE", entity=ent_id, file=map_file, line=map_line):
                tb_amt = sum(
                    (
                        r.signed_amount
                        for r in data.trial_balances.get(ent_id, [])
                        if _strip_leading_zeros(r.local_code) == _strip_leading_zeros(local_code)
                    ),
                    Decimal("0"),
                )
                ccy = entity_by_id[ent_id].functional_currency if ent_id in entity_by_id else None
                issues.append(
                    Issue(
                        code="MAPPING_OVERRIDE",
                        file=map_file,
                        line=map_line,
                        entity=ent_id,
                        amount_affected=abs(tb_amt) if tb_amt != Decimal("0") else None,
                        currency=ccy,
                        action="assumed",
                        message=(
                            f"Overrode {ent_id} mapping for {local_code} ('{mapping_obj.local_name}') "
                            f"from {mapping_obj.group_code} to {target_group} "
                            f"({coa_by_code[target_group].account_name}, {coa_by_code[target_group].statement}/"
                            f"{coa_by_code[target_group].account_type})."
                        ),
                    )
                )

    # 1. Aggregate local trial balances + approved journals in each entity's functional currency.
    local_balances: dict[str, dict[str, Decimal]] = {
        ent_id: defaultdict(Decimal) for ent_id in entity_ids
    }
    local_sources: dict[str, dict[str, list[str]]] = {
        ent_id: defaultdict(list) for ent_id in entity_ids
    }

    for ent_id, rows in data.trial_balances.items():
        local_balances.setdefault(ent_id, defaultdict(Decimal))
        local_sources.setdefault(ent_id, defaultdict(list))
        for row in rows:
            group_code = _resolve_group_code(
                ent_id,
                row.local_code,
                coa_by_code,
                coa_norm,
                map_exact_by_entity,
                map_norm_by_entity,
                overrides,
                issues,
                row.source_ref,
                amount_affected=row.signed_amount,
                currency=row.functional_currency,
            )
            local_balances[ent_id][group_code] += row.signed_amount
            local_sources[ent_id][group_code].append(row.source_ref)

    for entry in approved_journals:
        ent_id = entry.entity
        local_balances.setdefault(ent_id, defaultdict(Decimal))
        local_sources.setdefault(ent_id, defaultdict(list))
        ccy = entity_by_id[ent_id].functional_currency if ent_id in entity_by_id else None
        for line in entry.lines:
            net_line = line.debit - line.credit
            ref = line.source_ref or entry.source_ref
            group_code = _resolve_group_code(
                ent_id,
                line.account,
                coa_by_code,
                coa_norm,
                map_exact_by_entity,
                map_norm_by_entity,
                overrides,
                issues,
                ref,
                amount_affected=net_line,
                currency=ccy,
            )
            local_balances[ent_id][group_code] += net_line
            local_sources[ent_id][group_code].append(ref)

    # 2. Foreign Currency Items Inside Entity Books (Policy 3).
    closing_rate_as_of = next(
        (r.as_of for r in data.fx_rates if r.rate_type == "closing"),
        period_end.isoformat(),
    )
    missing_fx_bank_status: SgdBankStatus | None = None
    unvalued_fx_pending: list[dict[str, object]] = []
    excluded_bs_local_by_entity: dict[str, Decimal] = defaultdict(Decimal)
    ic_payable_retrans_diff_by_entity: dict[str, Decimal] = defaultdict(Decimal)
    ic_payable_retrans_notes: list[str] = []

    for ent_id, rows in data.trial_balances.items():
        for row in rows:
            if row.txn_currency is None or row.txn_currency == row.functional_currency:
                continue
            target_group = _resolve_group_code(
                ent_id,
                row.local_code,
                coa_by_code,
                coa_norm,
                map_exact_by_entity,
                map_norm_by_entity,
                overrides,
                issues,
                row.source_ref,
            )
            rate, fx_srcs, fx_objs = fx.get_rate_object_with_sources(
                row.functional_currency, row.txn_currency, "closing"
            )
            row_file, row_line = _split_source_ref(row.source_ref)
            if rate is None:
                # Never invent, fall back to opening/average rates, or assume carrying amount:
                # exclude the carrying amount from known balances so the unknown value is treated as null.
                amt_disp = abs(row.txn_amount) if row.txn_amount is not None else abs(row.signed_amount)
                local_balances[ent_id][target_group] -= row.signed_amount
                target_acc = coa_by_code[target_group]
                if target_acc.statement == "BS":
                    excluded_bs_local_by_entity[ent_id] += row.signed_amount
                reason = (
                    f"Missing {row.functional_currency}/{row.txn_currency} closing rate at "
                    f"{closing_rate_as_of} in fx_rates.csv"
                )
                unvalued_fx_pending.append(
                    {
                        "entity": ent_id,
                        "local_code": row.local_code,
                        "local_name": row.local_name,
                        "group_account_code": target_group,
                        "group_account_name": target_acc.account_name,
                        "account_type": target_acc.account_type,
                        "statement": target_acc.statement,
                        "txn_currency": row.txn_currency,
                        "txn_amount": row.txn_amount if row.txn_amount is not None else row.signed_amount,
                        "functional_currency": row.functional_currency,
                        "excluded_carrying_local": row.signed_amount,
                        "reason": reason,
                        "source_rows": [row.source_ref],
                    }
                )
                if not _has_issue(issues, code="MISSING_FX_RATE", entity=ent_id, file=row_file, line=row_line):
                    issues.append(
                        Issue(
                            code="MISSING_FX_RATE",
                            file=row_file,
                            line=row_line,
                            entity=ent_id,
                            amount_affected=amt_disp,
                            currency=row.txn_currency,
                            action="blocked",
                            message=(
                                f"Missing closing FX rate for {row.functional_currency}/{row.txn_currency} "
                                f"in fx_rates.csv required to retranslate {ent_id} account {row.local_code}."
                            ),
                        )
                    )
                if not _has_issue(
                    issues, code="FX_BALANCE_EXCLUDED_AS_NULL", entity=ent_id, file=row_file, line=row_line
                ):
                    issues.append(
                        Issue(
                            code="FX_BALANCE_EXCLUDED_AS_NULL",
                            file=row_file,
                            line=row_line,
                            entity=ent_id,
                            amount_affected=abs(row.signed_amount),
                            currency=row.functional_currency,
                            action="flagged",
                            message=(
                                f"Excluded un-retranslated carrying amount ({row.signed_amount} "
                                f"{row.functional_currency}) for {ent_id} account {row.local_code} "
                                f"('{row.local_name}', {amt_disp} {row.txn_currency}) from reported totals; "
                                f"treated as null due to missing {row.functional_currency}/{row.txn_currency} closing rate."
                            ),
                        )
                    )
                if (
                    target_acc.cash_flow_category == "Cash"
                    or "cash" in target_acc.account_name.lower()
                    or "bank" in target_acc.account_name.lower()
                ):
                    missing_fx_bank_status = SgdBankStatus(
                        value=None,
                        reason=reason,
                    )
            else:
                if row.txn_amount is None:
                    continue
                retranslated = row.txn_amount / rate
                diff = retranslated - row.signed_amount
                local_balances[ent_id][target_group] += diff
                local_balances[ent_id][roles.fx_gain_loss] -= diff
                local_sources[ent_id][target_group].extend([row.source_ref, *fx_srcs])
                local_sources[ent_id][roles.fx_gain_loss].extend([row.source_ref, *fx_srcs])
                if target_group == roles.ic_payable:
                    ic_payable_retrans_diff_by_entity[ent_id] += abs(diff)
                    rate_as_of = fx_objs[0].as_of if len(fx_objs) == 1 else closing_rate_as_of
                    ic_payable_retrans_notes.append(
                        f"FX retranslation on {ent_id} {target_group} ({row.txn_amount:,.2f} {row.txn_currency} "
                        f"from historical {row.functional_currency} carrying value to {rate_as_of} "
                        f"{row.functional_currency}/{row.txn_currency} closing rate {rate})."
                    )

    if missing_fx_bank_status is None:
        missing_fx_bank_status = SgdBankStatus(
            value=None,
            reason=f"No foreign-currency cash account missing closing rate at {closing_rate_as_of}",
        )

    # 3. Intercompany Reconciliation & Elimination (Policy 5).
    eliminations: list[EliminationLine] = []

    grouped_ic: dict[tuple[tuple[str, str], str], list[IntercompanyRow]] = defaultdict(list)
    for ic_row in data.intercompany:
        pair = (min(ic_row.reporting_entity, ic_row.counterparty), max(ic_row.reporting_entity, ic_row.counterparty))
        grouped_ic[(pair, ic_row.doc_ref)].append(ic_row)

    in_transit_rows: list[IntercompanyRow] = []
    for (_pair, _doc_ref), ic_entries in grouped_ic.items():
        reporting_sides = {r.reporting_entity for r in ic_entries}
        if len(reporting_sides) == 1:
            in_transit_rows.extend(ic_entries)

    in_transit_doc_total = Decimal("0")
    in_transit_pres_total = Decimal("0")
    in_transit_doc_refs: list[str] = []

    for ic_row in in_transit_rows:
        # Receiving entity (counterparty) records the in-transit item at closing rate.
        in_transit_pres, ic_fx_srcs = fx.to_presentation_with_sources(
            ic_row.doc_amount, ic_row.doc_currency, "closing"
        )
        if in_transit_pres is None:
            raise ValueError(f"Missing closing FX rate for in-transit IC item {ic_row.doc_ref}")

        recv_entity = ic_row.counterparty
        line_srcs = _dedupe_preserve_order([ic_row.source_ref, *ic_fx_srcs])

        eliminations.append(
            EliminationLine(
                entry_id="ELIM-IC-TRANSIT",
                description=f"Record in-transit invoice {ic_row.doc_ref} on {recv_entity} books at closing rate",
                account_code=roles.ic_expense,
                amount_gbp=in_transit_pres,
                source_rows=line_srcs,
            )
        )
        eliminations.append(
            EliminationLine(
                entry_id="ELIM-IC-TRANSIT",
                description=f"Record in-transit invoice {ic_row.doc_ref} on {recv_entity} books at closing rate",
                account_code=roles.ic_payable,
                amount_gbp=-in_transit_pres,
                source_rows=line_srcs,
            )
        )
        in_transit_doc_total += ic_row.doc_amount
        in_transit_pres_total += in_transit_pres
        in_transit_doc_refs.append(ic_row.doc_ref)

    # Identify IC receivable/income entity and IC payable/expense entity dynamically.
    ic_recv_entity = next(
        (eid for eid in entity_ids if local_balances[eid].get(roles.ic_receivable, Decimal("0")) != Decimal("0")),
        in_transit_rows[0].reporting_entity if in_transit_rows else entity_ids[0],
    )
    ic_pay_entity = next(
        (eid for eid in entity_ids if local_balances[eid].get(roles.ic_payable, Decimal("0")) != Decimal("0")),
        in_transit_rows[0].counterparty if in_transit_rows else entity_ids[-1],
    )
    ic_recv_ccy = entity_by_id[ic_recv_entity].functional_currency
    ic_pay_ccy = entity_by_id[ic_pay_entity].functional_currency

    ic_pay_raw_local = sum(
        (
            r.signed_amount
            for r in data.trial_balances.get(ic_pay_entity, [])
            if _resolve_group_code(
                ic_pay_entity,
                r.local_code,
                coa_by_code,
                coa_norm,
                map_exact_by_entity,
                map_norm_by_entity,
                overrides,
                issues,
                r.source_ref,
            )
            == roles.ic_payable
        ),
        Decimal("0"),
    )
    ic_pay_raw_pres, _ = fx.to_presentation_with_sources(ic_pay_raw_local, ic_pay_ccy, "closing")
    if ic_pay_raw_pres is None:
        raise ValueError(f"Missing closing FX rate for {ic_pay_entity} {roles.ic_payable}")

    ic_recv_pres, ic_recv_fx_srcs = fx.to_presentation_with_sources(
        local_balances[ic_recv_entity][roles.ic_receivable], ic_recv_ccy, "closing"
    )
    if ic_recv_pres is None:
        raise ValueError(f"Missing {pres_ccy}/{ic_recv_ccy} closing rate for {ic_recv_entity} {roles.ic_receivable} elimination")

    ic_pay_bal_pres, ic_pay_fx_srcs = fx.to_presentation_with_sources(
        local_balances[ic_pay_entity][roles.ic_payable], ic_pay_ccy, "closing"
    )
    if ic_pay_bal_pres is None:
        raise ValueError(f"Missing {pres_ccy}/{ic_pay_ccy} closing rate for {ic_pay_entity} {roles.ic_payable} elimination")

    in_transit_srcs_all = _dedupe_preserve_order(
        [src for el in eliminations if el.entry_id == "ELIM-IC-TRANSIT" for src in el.source_rows]
    )
    ic_pay_adjusted_pres = ic_pay_bal_pres - in_transit_pres_total

    ic_recv_srcs = _dedupe_preserve_order([*local_sources[ic_recv_entity][roles.ic_receivable], *ic_recv_fx_srcs])
    ic_pay_srcs = _dedupe_preserve_order([*local_sources[ic_pay_entity][roles.ic_payable], *ic_pay_fx_srcs, *in_transit_srcs_all])

    eliminations.append(
        EliminationLine(
            entry_id="ELIM-IC-BS",
            description=f"Eliminate intercompany receivable ({ic_recv_entity} {roles.ic_receivable}) against payable ({ic_pay_entity} {roles.ic_payable})",
            account_code=roles.ic_receivable,
            amount_gbp=-ic_recv_pres,
            source_rows=ic_recv_srcs,
        )
    )
    eliminations.append(
        EliminationLine(
            entry_id="ELIM-IC-BS",
            description=f"Eliminate intercompany payable ({ic_pay_entity} {roles.ic_payable}) against receivable ({ic_recv_entity} {roles.ic_receivable})",
            account_code=roles.ic_payable,
            amount_gbp=-ic_pay_adjusted_pres,
            source_rows=ic_pay_srcs,
        )
    )
    ic_bs_residual = ic_recv_pres + ic_pay_adjusted_pres
    if abs(ic_bs_residual) > Decimal("1e-18"):
        eliminations.append(
            EliminationLine(
                entry_id="ELIM-IC-BS",
                description="FX residual on intercompany BS elimination",
                account_code=roles.fx_gain_loss,
                amount_gbp=ic_bs_residual,
                source_rows=_dedupe_preserve_order([*ic_recv_srcs, *ic_pay_srcs]),
            )
        )

    ic_rev_rate_type = "closing" if ic_recv_ccy == pres_ccy else "average"
    ic_rev_pres, ic_rev_fx_srcs = fx.to_presentation_with_sources(
        local_balances[ic_recv_entity][roles.ic_revenue], ic_recv_ccy, ic_rev_rate_type
    )
    if ic_rev_pres is None:
        raise ValueError(f"Missing {pres_ccy}/{ic_recv_ccy} {ic_rev_rate_type} rate for {ic_recv_entity} {roles.ic_revenue} elimination")

    ic_exp_rate_type = "closing" if ic_pay_ccy == pres_ccy else "average"
    ic_exp_pres, ic_exp_fx_srcs = fx.to_presentation_with_sources(
        local_balances[ic_pay_entity][roles.ic_expense], ic_pay_ccy, ic_exp_rate_type
    )
    if ic_exp_pres is None:
        raise ValueError(f"Missing {pres_ccy}/{ic_pay_ccy} {ic_exp_rate_type} rate for {ic_pay_entity} {roles.ic_expense} elimination")

    ic_exp_adjusted_pres = ic_exp_pres + in_transit_pres_total

    ic_rev_srcs = _dedupe_preserve_order([*local_sources[ic_recv_entity][roles.ic_revenue], *ic_rev_fx_srcs])
    ic_exp_srcs = _dedupe_preserve_order([*local_sources[ic_pay_entity][roles.ic_expense], *ic_exp_fx_srcs, *in_transit_srcs_all])
    ic_pl_fx_diff = ic_rev_pres + ic_exp_adjusted_pres

    eliminations.append(
        EliminationLine(
            entry_id="ELIM-IC-PL",
            description=f"Eliminate {ic_recv_entity} intercompany management fee income ({roles.ic_revenue})",
            account_code=roles.ic_revenue,
            amount_gbp=-ic_rev_pres,
            source_rows=ic_rev_srcs,
        )
    )
    eliminations.append(
        EliminationLine(
            entry_id="ELIM-IC-PL",
            description=f"Eliminate {ic_pay_entity} intercompany management fee expense ({roles.ic_expense})",
            account_code=roles.ic_expense,
            amount_gbp=-ic_exp_adjusted_pres,
            source_rows=ic_exp_srcs,
        )
    )
    eliminations.append(
        EliminationLine(
            entry_id="ELIM-IC-PL",
            description=f"Book remaining FX rate difference on IC P&L elimination to {roles.fx_gain_loss}",
            account_code=roles.fx_gain_loss,
            amount_gbp=ic_pl_fx_diff,
            source_rows=_dedupe_preserve_order([*ic_rev_srcs, *ic_exp_srcs]),
        )
    )

    bs_total_raw_diff = ic_recv_pres - abs(ic_pay_raw_pres)
    ic_causes: list[str] = []
    for ic_row in in_transit_rows:
        ic_causes.append(
            f"In-transit invoice(s) ({ic_row.doc_ref}): "
            f"{ic_row.doc_amount} {ic_row.doc_currency} recorded by {ic_row.reporting_entity} "
            f"on {ic_row.doc_date.isoformat()}, missing in {ic_row.counterparty} books."
        )
    ic_causes.extend(ic_payable_retrans_notes)
    avg_rate_desc = _format_rate_value(fx, pres_ccy, ic_recv_ccy, ic_rev_rate_type)
    close_rate_desc = _format_rate_value(fx, pres_ccy, ic_recv_ccy, "closing")
    ic_causes.append(
        f"FX rate difference on P&L IC elimination: {ic_recv_entity} {roles.ic_revenue} translated at "
        f"{period_label} {ic_rev_rate_type} ({avg_rate_desc}) vs {ic_pay_entity} {roles.ic_expense} "
        f"recorded at invoice-date rates and closing rate ({close_rate_desc})."
    )

    ic_breakdown = IntercompanyDifferenceBreakdown(
        in_transit_doc_ref=", ".join(in_transit_doc_refs) or "none",
        in_transit_usd=in_transit_doc_total,
        in_transit_gbp=in_transit_pres_total,
        bs_fx_retranslation_gbp=ic_payable_retrans_diff_by_entity.get(ic_pay_entity, Decimal("0")),
        bs_total_difference_gbp=bs_total_raw_diff,
        pl_fx_rate_difference_gbp=abs(ic_pl_fx_diff),
        net_after_elimination_gbp=Decimal("0"),
        causes=ic_causes,
    )

    # 4. Identify Parent, Full-Year Subsidiaries, and Mid-Year Acquired Subsidiaries.
    parent_entity = next((e for e in data.entities if e.ownership_pct is None), data.entities[0])
    mid_year_subs = [
        e
        for e in data.entities
        if e.entity_id != parent_entity.entity_id
        and e.acquisition_date is not None
        and period_start <= e.acquisition_date <= period_end
    ]
    full_year_subs = [
        e
        for e in data.entities
        if e.entity_id != parent_entity.entity_id and e not in mid_year_subs
    ]

    assigned_inv_codes: set[str] = set()
    full_year_inv_map: dict[str, GroupAccount] = {}
    for sub in full_year_subs:
        inv_acc = _match_investment_account_to_subsidiary(sub, roles.investments, assigned_inv_codes)
        full_year_inv_map[sub.entity_id] = inv_acc
        assigned_inv_codes.add(inv_acc.account_code)

    mid_year_inv_map: dict[str, GroupAccount] = {}
    for sub in mid_year_subs:
        inv_acc = _match_investment_account_to_subsidiary(sub, roles.investments, assigned_inv_codes)
        mid_year_inv_map[sub.entity_id] = inv_acc
        assigned_inv_codes.add(inv_acc.account_code)

    # 4a. Full-year subsidiary investment eliminations.
    parent_ccy = parent_entity.functional_currency
    parent_inv_sources_all: list[str] = []
    full_year_sc_sources_all: list[str] = []
    full_year_re_sources_all: list[str] = []

    for sub in full_year_subs:
        inv_acc = full_year_inv_map[sub.entity_id]
        inv_code = inv_acc.account_code
        sub_ccy = sub.functional_currency

        parent_inv_pres, parent_inv_fx_srcs = fx.to_presentation_with_sources(
            local_balances[parent_entity.entity_id][inv_code], parent_ccy, "closing"
        )
        if parent_inv_pres is None:
            raise ValueError(f"Missing {pres_ccy}/{parent_ccy} closing rate for {parent_entity.entity_id} {inv_code}")

        sub_sc_pres, sub_sc_fx_srcs = fx.to_presentation_with_sources(
            local_balances[sub.entity_id][roles.share_capital], sub_ccy, "closing"
        )
        if sub_sc_pres is None:
            raise ValueError(f"Missing {pres_ccy}/{sub_ccy} closing rate for {sub.entity_id} {roles.share_capital}")

        inv_fx_diff = parent_inv_pres + sub_sc_pres
        parent_inv_srcs = _dedupe_preserve_order(
            [*local_sources[parent_entity.entity_id][inv_code], *parent_inv_fx_srcs]
        )
        sub_sc_srcs = _dedupe_preserve_order([*local_sources[sub.entity_id][roles.share_capital], *sub_sc_fx_srcs])
        parent_inv_sources_all.extend(parent_inv_srcs)
        full_year_sc_sources_all.extend(sub_sc_srcs)
        full_year_re_sources_all.extend(local_sources[sub.entity_id][roles.retained_earnings])

        eliminations.extend(
            [
                EliminationLine(
                    entry_id=f"ELIM-{sub.entity_id}-INV",
                    description=f"Eliminate {sub.entity_id} Share Capital ({roles.share_capital}) against {parent_entity.entity_id} investment",
                    account_code=roles.share_capital,
                    amount_gbp=-sub_sc_pres,
                    source_rows=sub_sc_srcs,
                ),
                EliminationLine(
                    entry_id=f"ELIM-{sub.entity_id}-INV",
                    description=f"Book FX translation difference on {parent_entity.entity_id} investment in {sub.entity_id} to {roles.translation_reserve}",
                    account_code=roles.translation_reserve,
                    amount_gbp=inv_fx_diff,
                    source_rows=_dedupe_preserve_order([*parent_inv_srcs, *sub_sc_srcs]),
                ),
                EliminationLine(
                    entry_id=f"ELIM-{sub.entity_id}-INV",
                    description=f"Eliminate {parent_entity.entity_id} Investment in {sub.legal_name} ({inv_code})",
                    account_code=inv_code,
                    amount_gbp=-parent_inv_pres,
                    source_rows=parent_inv_srcs,
                ),
            ]
        )

    # 4b. Mid-year acquisition accounting (Goodwill, NCI, post-acquisition P&L).
    goodwill_pres_total = Decimal("0")
    nci_closing_total = Decimal("0")
    nci_at_acq_spot_total = Decimal("0")
    nci_fx_translation_total = Decimal("0")
    profit_nci_total = Decimal("0")
    mid_year_pl_pres_by_group: dict[str, Decimal] = defaultdict(Decimal)
    mid_year_pl_pres_sources: dict[str, list[str]] = defaultdict(list)
    mid_year_pl_local_by_entity: dict[str, dict[str, Decimal]] = {}
    mid_year_closing_fx_srcs: list[str] = []
    mid_year_sc_srcs_all: list[str] = []
    mid_year_re_srcs_all: list[str] = []
    mid_year_pre_srcs_all: list[str] = []
    mid_year_inv_srcs_all: list[str] = []
    mid_year_ownership_by_entity: dict[str, Decimal] = {}
    mid_year_cons_by_entity: dict[str, Decimal] = {}
    mid_year_inv_pres_by_entity: dict[str, Decimal] = {}

    monthly_by_entity: dict[str, list] = defaultdict(list)
    for m_row in data.in_pl_monthly:
        monthly_by_entity[m_row.entity_id].append(m_row)

    for acq_sub in mid_year_subs:
        sub_id = acq_sub.entity_id
        sub_ccy = acq_sub.functional_currency
        if acq_sub.ownership_pct is None or acq_sub.acquisition_date is None:
            raise ValueError(f"Mid-year subsidiary {sub_id} must specify ownership_pct and acquisition_date")

        ownership_pct = acq_sub.ownership_pct / Decimal("100")
        nci_pct = Decimal("1") - ownership_pct
        mid_year_ownership_by_entity[sub_id] = ownership_pct
        acq_date: date = acq_sub.acquisition_date
        acq_month_cutoff = f"{acq_date.year:04d}-{acq_date.month:02d}"

        inv_acc = mid_year_inv_map[sub_id]
        inv_code = inv_acc.account_code

        pre_acq_pl_local = Decimal("0")
        pre_acq_sources: list[str] = []
        post_acq_pl_local_by_group: dict[str, Decimal] = defaultdict(Decimal)
        post_acq_pl_sources: dict[str, list[str]] = defaultdict(list)

        for m_row in monthly_by_entity.get(sub_id, []):
            group_code = _resolve_group_code(
                sub_id,
                m_row.ledger_code,
                coa_by_code,
                coa_norm,
                map_exact_by_entity,
                map_norm_by_entity,
                overrides,
                issues,
                m_row.source_ref,
                amount_affected=m_row.signed_amount,
                currency=sub_ccy,
            )
            if m_row.month < acq_month_cutoff:
                pre_acq_pl_local += m_row.signed_amount
                pre_acq_sources.append(m_row.source_ref)
            else:
                post_acq_pl_local_by_group[group_code] += m_row.signed_amount
                post_acq_pl_sources[group_code].append(m_row.source_ref)

        for entry in approved_journals:
            if entry.entity != sub_id or entry.date < acq_date:
                continue
            for line in entry.lines:
                ref = line.source_ref or entry.source_ref
                group_code = _resolve_group_code(
                    sub_id,
                    line.account,
                    coa_by_code,
                    coa_norm,
                    map_exact_by_entity,
                    map_norm_by_entity,
                    overrides,
                    issues,
                    ref,
                )
                if coa_by_code[group_code].statement == "PL":
                    post_acq_pl_local_by_group[group_code] += line.debit - line.credit
                    post_acq_pl_sources[group_code].append(ref)

        mid_year_pl_local_by_entity[sub_id] = post_acq_pl_local_by_group

        sub_sc_local = -local_balances[sub_id][roles.share_capital]
        sub_re_open_local = -local_balances[sub_id][roles.retained_earnings]
        sub_pre_acq_profit_local = -pre_acq_pl_local
        sub_net_assets_at_acq_local = sub_sc_local + sub_re_open_local + sub_pre_acq_profit_local

        parent_share_na_local = sub_net_assets_at_acq_local * ownership_pct
        nci_at_acq_local = sub_net_assets_at_acq_local * nci_pct

        # Determine consideration in subsidiary's functional currency.
        if india_consideration_inr is not None:
            consideration_local = india_consideration_inr
        elif (
            data.acquisition_note is not None
            and data.acquisition_note.consideration_amount is not None
            and (
                data.acquisition_note.consideration_currency is None
                or data.acquisition_note.consideration_currency == sub_ccy
            )
        ):
            consideration_local = data.acquisition_note.consideration_amount
        else:
            spot_rate = fx.get_rate(parent_ccy, sub_ccy, "spot")
            if spot_rate is None:
                raise ValueError(f"Missing spot FX rate {parent_ccy}/{sub_ccy} and consideration note for {sub_id}")
            consideration_local = (local_balances[parent_entity.entity_id][inv_code] * spot_rate).quantize(Decimal("1"))

        mid_year_cons_by_entity[sub_id] = consideration_local
        goodwill_local = consideration_local - parent_share_na_local

        goodwill_pres, gw_fx_srcs = fx.to_presentation_with_sources(goodwill_local, sub_ccy, "closing")
        if goodwill_pres is None:
            raise ValueError(f"Missing {pres_ccy}/{sub_ccy} closing rate for goodwill retranslation")
        goodwill_pres_total += goodwill_pres

        # Translate post-acquisition P&L at h2_average.
        sub_post_acq_pl_pres_sum = Decimal("0")
        for group_code, local_amt in post_acq_pl_local_by_group.items():
            pres_amt, fx_srcs = fx.to_presentation_with_sources(local_amt, sub_ccy, "h2_average")
            if pres_amt is None:
                raise ValueError(f"Missing {pres_ccy}/{sub_ccy} h2_average rate for {sub_id} P&L account {group_code}")
            mid_year_pl_pres_by_group[group_code] += pres_amt
            mid_year_pl_pres_sources[group_code].extend(
                _dedupe_preserve_order([*post_acq_pl_sources[group_code], *fx_srcs])
            )
            sub_post_acq_pl_pres_sum += pres_amt

        sub_post_acq_profit_pres = -sub_post_acq_pl_pres_sum
        sub_profit_nci = sub_post_acq_profit_pres * nci_pct
        profit_nci_total += sub_profit_nci

        # Eliminate parent investment against subsidiary pre-acquisition net assets + recognize Goodwill & NCI.
        parent_inv_pres, parent_inv_fx_srcs = fx.to_presentation_with_sources(
            local_balances[parent_entity.entity_id][inv_code], parent_ccy, "closing"
        )
        sub_sc_pres, sub_close_fx_srcs = fx.to_presentation_with_sources(sub_sc_local, sub_ccy, "closing")
        sub_re_open_pres, _ = fx.to_presentation_with_sources(sub_re_open_local, sub_ccy, "closing")
        sub_pre_acq_pres, _ = fx.to_presentation_with_sources(sub_pre_acq_profit_local, sub_ccy, "closing")
        nci_at_acq_close_pres, _ = fx.to_presentation_with_sources(nci_at_acq_local, sub_ccy, "closing")
        if (
            parent_inv_pres is None
            or sub_sc_pres is None
            or sub_re_open_pres is None
            or sub_pre_acq_pres is None
            or nci_at_acq_close_pres is None
        ):
            raise ValueError(f"Missing closing FX rate for {sub_id} acquisition elimination")

        mid_year_inv_pres_by_entity[sub_id] = parent_inv_pres
        parent_inv_srcs = _dedupe_preserve_order(
            [*local_sources[parent_entity.entity_id][inv_code], *parent_inv_fx_srcs]
        )
        sub_sc_srcs = _dedupe_preserve_order([*local_sources[sub_id][roles.share_capital], *sub_close_fx_srcs])
        sub_re_srcs = _dedupe_preserve_order([*local_sources[sub_id][roles.retained_earnings], *sub_close_fx_srcs])
        sub_pre_srcs = _dedupe_preserve_order([*pre_acq_sources, *sub_close_fx_srcs])
        gw_srcs = _dedupe_preserve_order(
            [*local_sources[parent_entity.entity_id][inv_code], *sub_sc_srcs, *sub_re_srcs, *sub_pre_srcs, *gw_fx_srcs]
        )

        mid_year_closing_fx_srcs.extend(sub_close_fx_srcs)
        mid_year_sc_srcs_all.extend(sub_sc_srcs)
        mid_year_re_srcs_all.extend(sub_re_srcs)
        mid_year_pre_srcs_all.extend(sub_pre_srcs)
        mid_year_inv_srcs_all.extend(parent_inv_srcs)

        acq_fx_diff = parent_inv_pres - (
            sub_sc_pres + sub_re_open_pres + sub_pre_acq_pres + goodwill_pres - nci_at_acq_close_pres
        )
        nci_pct_disp = f"{(nci_pct * Decimal('100')):.2f}".rstrip("0").rstrip(".")

        eliminations.extend(
            [
                EliminationLine(
                    entry_id=f"ELIM-{sub_id}-ACQ",
                    description=f"Eliminate {sub_id} pre-acquisition Share Capital ({sub_sc_local:,.2f} {sub_ccy} at closing)",
                    account_code=roles.share_capital,
                    amount_gbp=sub_sc_pres,
                    source_rows=sub_sc_srcs,
                ),
                EliminationLine(
                    entry_id=f"ELIM-{sub_id}-ACQ",
                    description=f"Eliminate {sub_id} opening Reserves & Surplus ({sub_re_open_local:,.2f} {sub_ccy} at closing)",
                    account_code=roles.retained_earnings,
                    amount_gbp=sub_re_open_pres,
                    source_rows=sub_re_srcs,
                ),
                EliminationLine(
                    entry_id=f"ELIM-{sub_id}-ACQ",
                    description=(
                        f"Eliminate {sub_id} pre-acquisition profit prior to {acq_date.isoformat()} "
                        f"({sub_pre_acq_profit_local:,.2f} {sub_ccy} at closing)"
                    ),
                    account_code=roles.retained_earnings,
                    amount_gbp=sub_pre_acq_pres,
                    source_rows=sub_pre_srcs,
                ),
                EliminationLine(
                    entry_id=f"ELIM-{sub_id}-ACQ",
                    description=f"Recognize Goodwill on {sub_id} acquisition ({goodwill_local:,.2f} {sub_ccy} at closing)",
                    account_code=roles.goodwill,
                    amount_gbp=goodwill_pres,
                    source_rows=gw_srcs,
                ),
                EliminationLine(
                    entry_id=f"ELIM-{sub_id}-ACQ",
                    description=f"Recognize {nci_pct_disp}% NCI at acquisition ({nci_at_acq_local:,.2f} {sub_ccy} at closing)",
                    account_code=roles.nci,
                    amount_gbp=-nci_at_acq_close_pres,
                    source_rows=_dedupe_preserve_order([*sub_sc_srcs, *sub_re_srcs, *sub_pre_srcs]),
                ),
                EliminationLine(
                    entry_id=f"ELIM-{sub_id}-ACQ",
                    description=f"Eliminate {parent_entity.entity_id} Investment in {acq_sub.legal_name} ({inv_code})",
                    account_code=inv_code,
                    amount_gbp=-parent_inv_pres,
                    source_rows=parent_inv_srcs,
                ),
                EliminationLine(
                    entry_id=f"ELIM-{sub_id}-ACQ",
                    description=f"Book FX translation difference on {sub_id} acquisition consideration vs closing {sub_ccy}",
                    account_code=roles.translation_reserve,
                    amount_gbp=acq_fx_diff,
                    source_rows=_dedupe_preserve_order([*parent_inv_srcs, *gw_srcs]),
                ),
            ]
        )

        # NCI closing (Method 1: proportionate share of closing net assets at closing rate; Method 2: spot + profit + FX).
        sub_closing_na_local = (
            sum(
                (
                    amt
                    for code, amt in local_balances[sub_id].items()
                    if coa_by_code[code].statement == "BS" and coa_by_code[code].account_type in ("Asset", "Liability")
                ),
                Decimal("0"),
            )
            + excluded_bs_local_by_entity.get(sub_id, Decimal("0"))
        )
        sub_closing_na_pres, _ = fx.to_presentation_with_sources(sub_closing_na_local, sub_ccy, "closing")
        if sub_closing_na_pres is None:
            raise ValueError(f"Missing {pres_ccy}/{sub_ccy} closing rate for {sub_id} closing net assets")
        sub_nci_closing = sub_closing_na_pres * nci_pct

        sub_nci_at_acq_spot, _ = fx.to_presentation_with_sources(nci_at_acq_local, sub_ccy, "spot")
        if sub_nci_at_acq_spot is None:
            raise ValueError(f"Missing {pres_ccy}/{sub_ccy} spot rate for NCI acquisition cross-check")
        sub_post_acq_profit_local = -sum(post_acq_pl_local_by_group.values(), Decimal("0"))
        sub_post_acq_profit_at_close, _ = fx.to_presentation_with_sources(sub_post_acq_profit_local, sub_ccy, "closing")
        if sub_post_acq_profit_at_close is None:
            raise ValueError(f"Missing {pres_ccy}/{sub_ccy} closing rate for NCI profit cross-check")

        sub_nci_fx = (nci_at_acq_close_pres - sub_nci_at_acq_spot) + (
            sub_post_acq_profit_at_close * nci_pct - sub_profit_nci
        )
        sub_nci_reconciled = sub_nci_at_acq_spot + sub_profit_nci + sub_nci_fx
        if abs(sub_nci_closing - sub_nci_reconciled) > Decimal("1e-12"):
            raise AssertionError(
                f"NCI closing reconciliation mismatch for {sub_id}: {sub_nci_closing} vs {sub_nci_reconciled}"
            )

        nci_closing_total += sub_nci_closing
        nci_at_acq_spot_total += sub_nci_at_acq_spot
        nci_fx_translation_total += sub_nci_fx

    # 5. Translate & Aggregate Remaining Assets, Liabilities, and P&L into Group Consolidated TB.
    ctb_amounts: dict[str, Decimal] = defaultdict(Decimal)
    ctb_sources: dict[str, list[str]] = defaultdict(list)
    mid_year_ids = {s.entity_id for s in mid_year_subs}

    for ent in data.entities:
        ent_id = ent.entity_id
        ent_ccy = ent.functional_currency
        for group_code, amt in local_balances[ent_id].items():
            acct = coa_by_code[group_code]
            if acct.statement == "BS" and acct.account_type in ("Asset", "Liability"):
                pres_amt, fx_srcs = fx.to_presentation_with_sources(amt, ent_ccy, "closing")
                if pres_amt is None:
                    raise ValueError(f"Missing closing FX rate for {ent_id} BS account {group_code}")
                ctb_amounts[group_code] += pres_amt
                ctb_sources[group_code].extend([*local_sources[ent_id][group_code], *fx_srcs])
            elif acct.statement == "PL" and ent_id not in mid_year_ids:
                rate_type = "closing" if ent_ccy == pres_ccy else "average"
                pres_amt, fx_srcs = fx.to_presentation_with_sources(amt, ent_ccy, rate_type)
                if pres_amt is None:
                    raise ValueError(f"Missing {rate_type} FX rate for {ent_id} P&L account {group_code}")
                ctb_amounts[group_code] += pres_amt
                ctb_sources[group_code].extend([*local_sources[ent_id][group_code], *fx_srcs])

    # Add post-acquisition P&L for mid-year acquired subsidiaries.
    for group_code, pres_amt in mid_year_pl_pres_by_group.items():
        ctb_amounts[group_code] += pres_amt
        ctb_sources[group_code].extend(mid_year_pl_pres_sources[group_code])

    # Apply BS/PL eliminations to consolidated TB (excluding equity lines handled via Group Equity anchor below).
    for elim in eliminations:
        if coa_by_code[elim.account_code].account_type != "Equity":
            ctb_amounts[elim.account_code] += elim.amount_gbp
            ctb_sources[elim.account_code].extend(elim.source_rows)

    # Zero out tiny 1e-24 decimal subtraction dust on fully-eliminated IC/Investment accounts.
    eliminated_non_equity_codes = {
        elim.account_code
        for elim in eliminations
        if coa_by_code[elim.account_code].account_type != "Equity"
        and elim.account_code not in {roles.fx_gain_loss, roles.goodwill}
    }
    for zeroed_code in eliminated_non_equity_codes:
        if abs(ctb_amounts[zeroed_code]) < Decimal("1e-18"):
            ctb_amounts[zeroed_code] = Decimal("0")

    # Compute P&L totals (Profit is credit-positive = -signed_sum).
    group_revenue = sum(
        (-ctb_amounts[acc.account_code] for acc in data.group_coa if acc.account_type == "Revenue"),
        Decimal("0"),
    )
    total_expenses = sum(
        (ctb_amounts[acc.account_code] for acc in data.group_coa if acc.account_type == "Expense"),
        Decimal("0"),
    )
    group_profit = group_revenue - total_expenses
    profit_nci = profit_nci_total
    profit_owners = group_profit - profit_nci

    # Opening Group Equity anchored to prior_year_group.csv (credit-positive amounts).
    prior_by_code = {row.group_account: row for row in data.prior_year_equity}
    open_share_cap = prior_by_code[roles.share_capital].amount_gbp
    open_ret_earn = prior_by_code[roles.retained_earnings].amount_gbp
    open_trans_res = prior_by_code[roles.translation_reserve].amount_gbp
    open_nci = prior_by_code[roles.nci].amount_gbp
    prior_year_as_of = max(row.as_of for row in data.prior_year_equity).isoformat()

    # Consolidated Assets & Liabilities totals (known balances excluding unvalued FX items).
    known_total_assets = sum(
        (ctb_amounts[acc.account_code] for acc in data.group_coa if acc.account_type == "Asset"),
        Decimal("0"),
    )
    known_total_liabilities = sum(
        (-ctb_amounts[acc.account_code] for acc in data.group_coa if acc.account_type == "Liability"),
        Decimal("0"),
    )
    known_total_net_assets = known_total_assets - known_total_liabilities

    unvalued_fx_items: list[UnvaluedFXItem] = []
    for pending in unvalued_fx_pending:
        ent_id = str(pending["entity"])
        ent_ccy = str(pending["functional_currency"])
        stmt = str(pending["statement"])
        local_carrying = pending["excluded_carrying_local"]
        assert isinstance(local_carrying, Decimal)
        if stmt == "BS":
            rate_type = "closing"
        elif ent_id in mid_year_ids:
            rate_type = "h2_average"
        else:
            rate_type = "closing" if ent_ccy == pres_ccy else "average"
        excl_pres, _ = fx.to_presentation_with_sources(local_carrying, ent_ccy, rate_type)
        if excl_pres is None:
            raise ValueError(f"Missing {pres_ccy}/{ent_ccy} {rate_type} rate for excluded carrying amount")
        unvalued_fx_items.append(
            UnvaluedFXItem(
                entity=ent_id,
                local_code=str(pending["local_code"]),
                local_name=str(pending["local_name"]),
                group_account_code=str(pending["group_account_code"]),
                group_account_name=str(pending["group_account_name"]),
                account_type=str(pending["account_type"]),
                statement=stmt,
                txn_currency=str(pending["txn_currency"]),
                txn_amount=pending["txn_amount"],  # type: ignore[arg-type]
                functional_currency=ent_ccy,
                excluded_carrying_local=local_carrying,
                excluded_carrying_gbp=excl_pres,
                value_gbp=None,
                reason=str(pending["reason"]),
                source_rows=list(pending["source_rows"]),  # type: ignore[arg-type]
            )
        )
    excluded_carrying_gbp = sum((item.excluded_carrying_gbp for item in unvalued_fx_items), Decimal("0"))
    excluded_bs_carrying_gbp = sum(
        (item.excluded_carrying_gbp for item in unvalued_fx_items if item.statement == "BS"),
        Decimal("0"),
    )

    # Compute exact FX translation reserve movement attributable to owners of the parent by components
    # and cross-check against the Balance Sheet / TB identity.
    parent_id = parent_entity.entity_id
    full_year_inv_total_local = sum(
        (local_balances[parent_id][inv_acc.account_code] for inv_acc in full_year_inv_map.values()),
        Decimal("0"),
    )
    parent_open_na_excl_fy_inv_local = (
        -(local_balances[parent_id][roles.share_capital] + local_balances[parent_id][roles.retained_earnings])
        - full_year_inv_total_local
    )
    parent_open_na_at_close, parent_close_fx_srcs = fx.to_presentation_with_sources(
        parent_open_na_excl_fy_inv_local, parent_ccy, "closing"
    )
    if parent_open_na_at_close is None:
        raise ValueError(f"Missing {pres_ccy}/{parent_ccy} closing rate for {parent_id} opening net assets")

    full_year_subs_open_at_close = Decimal("0")
    for sub in full_year_subs:
        sub_open_eq_local = -(
            local_balances[sub.entity_id][roles.share_capital] + local_balances[sub.entity_id][roles.retained_earnings]
        )
        sub_open_eq_pres, _ = fx.to_presentation_with_sources(sub_open_eq_local, sub.functional_currency, "closing")
        if sub_open_eq_pres is None:
            raise ValueError(f"Missing {pres_ccy}/{sub.functional_currency} closing rate for {sub.entity_id} opening equity")
        full_year_subs_open_at_close += sub_open_eq_pres

    comp1_open_fx = (parent_open_na_at_close + full_year_subs_open_at_close) - (
        open_share_cap + open_ret_earn + open_trans_res
    )

    comp2_full_year_pl_fx = Decimal("0")
    full_year_avg_fx_srcs: list[str] = []
    for ent in [parent_entity, *full_year_subs]:
        if ent.functional_currency == pres_ccy:
            continue
        ent_pl_local = -sum(
            (amt for code, amt in local_balances[ent.entity_id].items() if coa_by_code[code].statement == "PL"),
            Decimal("0"),
        )
        ent_pl_close, _ = fx.to_presentation_with_sources(ent_pl_local, ent.functional_currency, "closing")
        ent_pl_avg, avg_srcs = fx.to_presentation_with_sources(ent_pl_local, ent.functional_currency, "average")
        if ent_pl_close is None or ent_pl_avg is None:
            raise ValueError(f"Missing {pres_ccy}/{ent.functional_currency} rate for {ent.entity_id} P&L FX component")
        comp2_full_year_pl_fx += ent_pl_close - ent_pl_avg
        full_year_avg_fx_srcs.extend(avg_srcs)

    comp3_acq_fx = Decimal("0")
    comp4_mid_year_pl_fx = Decimal("0")
    for acq_sub in mid_year_subs:
        sub_id = acq_sub.entity_id
        sub_ccy = acq_sub.functional_currency
        cons_at_close, _ = fx.to_presentation_with_sources(mid_year_cons_by_entity[sub_id], sub_ccy, "closing")
        if cons_at_close is None:
            raise ValueError(f"Missing {pres_ccy}/{sub_ccy} closing rate for {sub_id} consideration FX component")
        comp3_acq_fx += cons_at_close - mid_year_inv_pres_by_entity[sub_id]

        sub_post_pl_local = -sum(mid_year_pl_local_by_entity[sub_id].values(), Decimal("0"))
        sub_post_pl_close, _ = fx.to_presentation_with_sources(sub_post_pl_local, sub_ccy, "closing")
        sub_post_pl_h2_avg, _ = fx.to_presentation_with_sources(sub_post_pl_local, sub_ccy, "h2_average")
        if sub_post_pl_close is None or sub_post_pl_h2_avg is None:
            raise ValueError(f"Missing {pres_ccy}/{sub_ccy} rate for {sub_id} P&L FX component")
        comp4_mid_year_pl_fx += mid_year_ownership_by_entity[sub_id] * (sub_post_pl_close - sub_post_pl_h2_avg)

    translation_reserve_movement_components = (
        comp1_open_fx + comp2_full_year_pl_fx + comp3_acq_fx + comp4_mid_year_pl_fx
    )
    closing_trans_res = open_trans_res + translation_reserve_movement_components
    closing_ret_earn = open_ret_earn + profit_owners
    known_total_equity = open_share_cap + closing_ret_earn + closing_trans_res + nci_closing_total

    # Cross-check against exact BS identity (Known Net Assets + Excluded Carrying BS == Known Total Equity).
    if abs((known_total_net_assets + excluded_bs_carrying_gbp) - known_total_equity) > Decimal("1e-12"):
        raise AssertionError(
            f"Consolidated balance sheet identity failed: "
            f"known_net_assets({known_total_net_assets}) + excluded_bs_carrying({excluded_bs_carrying_gbp}) "
            f"!= known_equity({known_total_equity})"
        )

    unvalued_group_codes = {item.group_account_code for item in unvalued_fx_items}
    has_unvalued_asset = any(item.account_type == "Asset" for item in unvalued_fx_items)
    has_unvalued_liability = any(item.account_type == "Liability" for item in unvalued_fx_items)
    has_unvalued_bs = has_unvalued_asset or has_unvalued_liability
    has_unvalued_foreign_bs = any(
        item.statement == "BS" and item.functional_currency != pres_ccy for item in unvalued_fx_items
    )

    total_assets: Decimal | None = None if has_unvalued_asset else known_total_assets
    total_liabilities: Decimal | None = None if has_unvalued_liability else known_total_liabilities
    total_equity: Decimal | None = None if has_unvalued_bs else known_total_equity
    translation_reserve_movement: Decimal | None = (
        None if has_unvalued_foreign_bs else translation_reserve_movement_components
    )

    bank_excluded_gbp = sum(
        (
            item.excluded_carrying_gbp
            for item in unvalued_fx_items
            if coa_by_code[item.group_account_code].cash_flow_category == "Cash"
            or "cash" in item.group_account_name.lower()
            or "bank" in item.group_account_name.lower()
        ),
        Decimal("0"),
    )
    if unvalued_fx_items:
        missing_fx_bank_status = SgdBankStatus(
            value=missing_fx_bank_status.value,
            reason=missing_fx_bank_status.reason,
            excluded_carrying_gbp=bank_excluded_gbp if bank_excluded_gbp != Decimal("0") else excluded_bs_carrying_gbp,
            known_total_assets=known_total_assets,
            known_total_equity=known_total_equity,
        )

    # Populate Equity lines in the unclosed Consolidated TB so sum(consolidated_tb) == 0.
    ctb_amounts[roles.share_capital] = -open_share_cap
    ctb_sources[roles.share_capital] = _dedupe_preserve_order(
        [
            prior_by_code[roles.share_capital].source_ref,
            *local_sources[parent_id][roles.share_capital],
            *full_year_sc_sources_all,
            *mid_year_sc_srcs_all,
        ]
    )

    ctb_amounts[roles.retained_earnings] = -open_ret_earn
    ctb_sources[roles.retained_earnings] = _dedupe_preserve_order(
        [
            prior_by_code[roles.retained_earnings].source_ref,
            *local_sources[parent_id][roles.retained_earnings],
            *full_year_re_sources_all,
            *mid_year_re_srcs_all,
        ]
    )

    ctb_amounts[roles.translation_reserve] = -closing_trans_res
    ctb_sources[roles.translation_reserve] = _dedupe_preserve_order(
        [
            prior_by_code[roles.translation_reserve].source_ref,
            *parent_close_fx_srcs,
            *full_year_avg_fx_srcs,
            *parent_inv_sources_all,
            *mid_year_inv_srcs_all,
            *mid_year_closing_fx_srcs,
        ]
    )

    ctb_amounts[roles.nci] = -(nci_closing_total - profit_nci)
    ctb_sources[roles.nci] = _dedupe_preserve_order(
        [
            prior_by_code[roles.nci].source_ref,
            *mid_year_sc_srcs_all,
            *mid_year_re_srcs_all,
            *mid_year_pre_srcs_all,
        ]
    )

    consolidated_tb: list[ConsolidatedTBRow] = []
    for acc in data.group_coa:
        srcs = _dedupe_preserve_order(ctb_sources[acc.account_code])
        known_bal = ctb_amounts[acc.account_code]
        bal = None if acc.account_code in unvalued_group_codes else known_bal
        consolidated_tb.append(
            ConsolidatedTBRow(
                account_code=acc.account_code,
                account_name=acc.account_name,
                account_type=acc.account_type,
                statement=acc.statement,
                normal_balance=acc.normal_balance,
                balance_gbp=bal,
                known_balance_gbp=known_bal,
                source_rows=srcs,
            )
        )

    equity_bridge = EquityBridge(
        opening_share_capital=open_share_cap,
        opening_retained_earnings=open_ret_earn,
        opening_translation_reserve=open_trans_res,
        opening_nci=open_nci,
        profit_owners=profit_owners,
        profit_nci=profit_nci,
        translation_reserve_movement=translation_reserve_movement_components,
        acquisition_nci_spot=nci_at_acq_spot_total,
        nci_translation_reserve_movement=nci_fx_translation_total,
        closing_share_capital=open_share_cap,
        closing_retained_earnings=closing_ret_earn,
        closing_translation_reserve=closing_trans_res,
        closing_nci=nci_closing_total,
        source_rows=_dedupe_preserve_order([row.source_ref for row in data.prior_year_equity]),
    )

    journal_summary = _build_journal_summary(
        data,
        approved_journals,
        issues,
        journal_counts=journal_counts,
    )

    sub_notes = [
        f"{sub.legal_name} post-acquisition {sub.acquisition_date.isoformat()} to {period_end.isoformat()}"
        for sub in mid_year_subs
        if sub.acquisition_date is not None
    ]
    pl_period_desc = f"{period_label} ({period_start.isoformat()} to {period_end.isoformat()}"
    if sub_notes:
        pl_period_desc += "; " + "; ".join(sub_notes)
    pl_period_desc += ")"

    metadata = ConsolidationMetadata(
        group_name=group_name,
        presentation_currency=pres_ccy,
        period_label=period_label,
        period_start=period_start.isoformat(),
        period_end=period_end.isoformat(),
        prior_year_as_of=prior_year_as_of,
        pl_period_description=pl_period_desc,
    )

    return ConsolidationResult(
        consolidated_tb=consolidated_tb,
        eliminations=eliminations,
        equity_bridge=equity_bridge,
        group_revenue=group_revenue,
        group_profit=group_profit,
        profit_owners=profit_owners,
        profit_nci=profit_nci,
        nci_closing=nci_closing_total,
        goodwill_closing=goodwill_pres_total,
        translation_reserve_movement=translation_reserve_movement,
        known_translation_reserve_movement=translation_reserve_movement_components,
        total_assets=total_assets,
        known_total_assets=known_total_assets,
        total_liabilities=total_liabilities,
        known_total_liabilities=known_total_liabilities,
        total_equity=total_equity,
        known_total_equity=known_total_equity,
        excluded_carrying_gbp=excluded_carrying_gbp,
        excluded_bs_carrying_gbp=excluded_bs_carrying_gbp,
        unvalued_fx_items=unvalued_fx_items,
        intercompany_difference=ic_breakdown,
        sgd_bank_gbp=missing_fx_bank_status,
        journals=journal_summary,
        issues=issues,
        metadata=metadata,
    )
