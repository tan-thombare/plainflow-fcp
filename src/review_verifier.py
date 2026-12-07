"""Deterministic Stage B LLM output verification, anti-hallucination, and traceability checks."""

from __future__ import annotations

import re
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field

from src.models import AccountMapping, GroupAccount, IngestedData, Issue, JournalEntry
from src.security import normalize_for_security_scan, scan_journal_entry_security
from src.validate import _resolve_code, _split_source_ref, _strip_leading_zeros, resolve_consolidation_context

if TYPE_CHECKING:
    from src.journals import LLMReviewItem

_STOPWORDS = frozenset({"for", "the", "and", "of", "on", "to", "in", "by", "with", "a", "an"})
_DEFERRAL_CUES = ("prepaid", "prepayment", "in advance", "advance", "deferred", "reclassify", "amortis", "amortiz")
_REVERSAL_CUES = ("reverse", "reversal", "write back", "write-back")
_ACCRUAL_REF_RE = re.compile(r"\b(?:[A-Z]{2,5}-[A-Z0-9-]{2,}|accrual|provision|prior)\b", re.IGNORECASE)
_YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")

# Monetary tokens: decimal numbers with fractional digits, comma-grouped numbers >= 1,000, or currency-tagged numbers.
_MONETARY_AMOUNT_RE = re.compile(
    r"(?:[$£€¥₹]|USD|GBP|EUR|INR|CHF|JPY|SGD)?\s*"
    r"(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+\.\d+)"
    r"(?:\s*(?:USD|GBP|EUR|INR|CHF|JPY|SGD))?\b",
    re.IGNORECASE,
)
_EXPLICIT_ACCOUNT_RE = re.compile(
    r"(?:\baccounts?\s*(?:codes?\s*)?[:#]?\s*([A-Z0-9][A-Z0-9_-]{1,15})"
    r"|\b([A-Z0-9][A-Z0-9_-]{1,15})\s+(?:debit|credit|dr|cr)\b)",
    re.IGNORECASE,
)
_CONTRADICTION_RE = re.compile(
    r"(?<!no\s)(?<!not\s)(?<!not\s a\s)\b(?:duplicate\s+of|should\s+be\s+held|hold\s+for\s+review|"
    r"out\s+of\s+period|unbalanced|prompt\s+injection|unmapped\s+account)\b",
    re.IGNORECASE,
)
_TAG_STRIP_RE = re.compile(r"</?UNTRUSTED_JOURNAL_DATA>", re.IGNORECASE)


class VerifiedReviewOutcome(BaseModel):
    """Post-processed and deterministically verified verdict for one Stage-A-passing journal."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    journal_id: str
    final_verdict: Literal["approve", "hold_for_review"]
    risk_type: str
    reason: str
    flags: list[str] = Field(default_factory=list)
    verification_status: Literal["verified", "overridden", "hallucination_flagged", "failed_safe", "missing"]
    verification_notes: list[str] = Field(default_factory=list)
    source_ref: str
    related_source_refs: list[str] = Field(default_factory=list)


def sanitize_llm_reason(reason: str) -> str:
    """Strip untrusted tags and invisible/control characters from LLM prose."""
    cleaned, _ = normalize_for_security_scan(reason)
    cleaned = _TAG_STRIP_RE.sub("", cleaned).strip()
    return cleaned or "No rationale provided."


def _desc_tokens(text: str) -> set[str]:
    tokens = set(re.findall(r"[a-z0-9]+", text.lower()))
    return tokens - _STOPWORDS


def _build_dynamic_id_regex(all_entries: list[JournalEntry]) -> re.Pattern[str] | None:
    """Derive a regex matching journal ID shapes present in the dataset without hardcoding prefixes."""
    prefixes: set[str] = set()
    for entry in all_entries:
        if "-" in entry.id:
            prefix = entry.id.split("-", 1)[0]
            if prefix:
                prefixes.add(re.escape(prefix))
    if not prefixes:
        return None
    joined = "|".join(sorted(prefixes, key=len, reverse=True))
    return re.compile(rf"\b(?:{joined})-\d+\b")


def _canonical_group_code(
    account_code: str,
    entity_id: str,
    coa_by_code: dict[str, GroupAccount],
    coa_norm: dict[str, GroupAccount],
    map_exact_by_entity: dict[str, dict[str, AccountMapping]],
    map_norm_by_entity: dict[str, dict[str, AccountMapping]],
) -> str | None:
    """Resolve a local or group account code to its canonical Group CoA code."""
    if entity_id in map_exact_by_entity:
        matched_map, _, _ = _resolve_code(
            account_code,
            map_exact_by_entity[entity_id],
            map_norm_by_entity[entity_id],
        )
        if matched_map is None:
            return None
        mapping: AccountMapping = matched_map  # type: ignore[assignment]
        coa_obj, _, _ = _resolve_code(mapping.group_code, coa_by_code, coa_norm)
        return coa_obj.account_code if coa_obj is not None else None  # type: ignore[attr-defined]

    coa_obj, _, _ = _resolve_code(account_code, coa_by_code, coa_norm)
    return coa_obj.account_code if coa_obj is not None else None  # type: ignore[attr-defined]


def _entry_valid_amounts(entry: JournalEntry) -> set[Decimal]:
    """Return all exact Decimal figures grounded in a journal entry."""
    amounts: set[Decimal] = set()
    total_debit = Decimal("0")
    total_credit = Decimal("0")
    for line in entry.lines:
        if line.debit != Decimal("0"):
            amounts.add(line.debit.normalize())
        if line.credit != Decimal("0"):
            amounts.add(line.credit.normalize())
        total_debit += line.debit
        total_credit += line.credit
    if total_debit != Decimal("0"):
        amounts.add(total_debit.normalize())
    if total_credit != Decimal("0"):
        amounts.add(total_credit.normalize())
    if total_debit != total_credit:
        amounts.add(abs(total_debit - total_credit).normalize())
    return amounts


def _entry_valid_accounts(
    entry: JournalEntry,
    coa_by_code: dict[str, GroupAccount],
    coa_norm: dict[str, GroupAccount],
    map_exact_by_entity: dict[str, dict[str, AccountMapping]],
    map_norm_by_entity: dict[str, dict[str, AccountMapping]],
) -> set[str]:
    """Return all local and resolved group account codes referenced by an entry."""
    codes: set[str] = set()
    for line in entry.lines:
        codes.add(line.account.upper())
        codes.add(_strip_leading_zeros(line.account).upper())
        group_code = _canonical_group_code(
            line.account,
            entry.entity,
            coa_by_code,
            coa_norm,
            map_exact_by_entity,
            map_norm_by_entity,
        )
        if group_code:
            codes.add(group_code.upper())
            codes.add(_strip_leading_zeros(group_code).upper())
    return codes


def _append_unique_issue(issues: list[Issue], issue: Issue, entry_id: str) -> None:
    for existing in issues:
        if existing.code == issue.code and existing.file == issue.file and existing.line == issue.line:
            if entry_id in existing.message:
                return
    issues.append(issue)


def _passes_stage_a_invariants(
    entry: JournalEntry,
    *,
    period_start,
    period_end,
    coa_by_code: dict[str, GroupAccount],
    coa_norm: dict[str, GroupAccount],
    map_exact_by_entity: dict[str, dict[str, AccountMapping]],
    map_norm_by_entity: dict[str, dict[str, AccountMapping]],
    blocked_ids: set[str],
) -> str | None:
    """Re-verify Stage A accounting and security invariants; return failure reason or None."""
    if entry.id in blocked_ids:
        return "Blocked issue exists for this journal entry."
    if scan_journal_entry_security(entry):
        return "Prompt-injection heuristic triggered during post-processing re-check."
    total_debit = sum((ln.debit for ln in entry.lines), Decimal("0"))
    total_credit = sum((ln.credit for ln in entry.lines), Decimal("0"))
    if total_debit != total_credit:
        return f"Unbalanced entry (debit {total_debit} != credit {total_credit})."
    if not (period_start <= entry.date <= period_end):
        return f"Date {entry.date.isoformat()} outside {period_start.isoformat()}..{period_end.isoformat()}."
    for line in entry.lines:
        if (
            _canonical_group_code(
                line.account,
                entry.entity,
                coa_by_code,
                coa_norm,
                map_exact_by_entity,
                map_norm_by_entity,
            )
            is None
        ):
            return f"Unmapped or invalid account '{line.account}'."
    return None


def _detect_cutoff_or_reversal_anomaly(
    entry: JournalEntry,
    *,
    period_start_year: int,
    period_end_year: int,
) -> str | None:
    """Detect deterministic out-of-period year references or unsupported reversals."""
    combined_text = " ".join([entry.description, *(ln.memo or "" for ln in entry.lines)])
    lower_text = combined_text.lower()

    has_deferral_rationale = any(cue in lower_text for cue in _DEFERRAL_CUES)
    if not has_deferral_rationale:
        for yr_str in _YEAR_RE.findall(combined_text):
            yr = int(yr_str)
            if yr < period_start_year or yr > period_end_year:
                return (
                    f"Deterministic cutoff check: description references year {yr} outside "
                    f"reporting period ({period_start_year}-{period_end_year}) without deferral rationale."
                )

    if any(cue in lower_text for cue in _REVERSAL_CUES):
        if not _ACCRUAL_REF_RE.search(combined_text):
            return (
                "Deterministic reversal check: reversal entry lacks an accrual/provision/document "
                "reference in description or memo."
            )

    return None


def verify_and_postprocess_reviews(
    *,
    stage_a_passed: list[JournalEntry],
    parsed_items: list[LLMReviewItem],
    data: IngestedData,
    issues: list[Issue],
) -> dict[str, VerifiedReviewOutcome]:
    """Verify LLM review outputs for integrity, traceability, hallucinations, and semantic invariants."""
    _, _, period_start, period_end, _ = resolve_consolidation_context(data)
    entity_ccy = {e.entity_id: e.functional_currency for e in data.entities}
    coa_by_code = {acc.account_code: acc for acc in data.group_coa}
    coa_norm = {_strip_leading_zeros(acc.account_code): acc for acc in data.group_coa}
    map_exact_by_entity: dict[str, dict[str, AccountMapping]] = {}
    map_norm_by_entity: dict[str, dict[str, AccountMapping]] = {}
    for entity_id, mappings in data.mappings.items():
        map_exact_by_entity[entity_id] = {m.local_code: m for m in mappings}
        map_norm_by_entity[entity_id] = {_strip_leading_zeros(m.local_code): m for m in mappings}

    all_entries_by_id = {e.id: e for e in data.journals}
    passed_by_id = {e.id: e for e in stage_a_passed}
    id_regex = _build_dynamic_id_regex(data.journals)

    entry_lines_by_id: dict[str, set[int]] = {}
    for e in data.journals:
        lines_set: set[int] = set()
        _, e_line = _split_source_ref(e.source_ref)
        if e_line is not None:
            lines_set.add(e_line)
        for ln in e.lines:
            if ln.source_ref is not None:
                _, l_line = _split_source_ref(ln.source_ref)
                if l_line is not None:
                    lines_set.add(l_line)
        entry_lines_by_id[e.id] = lines_set

    blocked_ids: set[str] = {
        e.id
        for iss in issues
        if iss.file == "adjustments.json" and iss.action == "blocked"
        for e in data.journals
        if (iss.line is not None and iss.line in entry_lines_by_id[e.id])
        or (iss.line is None and re.search(rf"\b{re.escape(e.id)}\b", iss.message))
    }

    # 1. Index parsed LLM items and detect duplicate / unknown (hallucinated) journal IDs.
    items_by_id: dict[str, list[LLMReviewItem]] = defaultdict(list)
    for item in parsed_items:
        if item.journal_id not in passed_by_id:
            status_note = (
                "Stage-A-rejected/quarantined entry"
                if item.journal_id in all_entries_by_id
                else "non-existent journal ID"
            )
            _append_unique_issue(
                issues,
                Issue(
                    code="LLM_HALLUCINATION_DETECTED",
                    file="adjustments.json",
                    line=None,
                    entity=None,
                    amount_affected=None,
                    currency=None,
                    action="flagged",
                    message=(
                        f"Stage B LLM returned review for {status_note} '{item.journal_id}' "
                        "which was not in the Stage-A-approved batch; verdict ignored."
                    ),
                ),
                item.journal_id,
            )
            continue
        items_by_id[item.journal_id].append(item)

    outcomes: dict[str, VerifiedReviewOutcome] = {}

    # 2. Per-entry integrity, traceability, and anti-hallucination verification.
    for entry in stage_a_passed:
        entry_file, entry_line = _split_source_ref(entry.source_ref)
        ccy = entity_ccy.get(entry.entity)
        amt = max(
            sum((ln.debit for ln in entry.lines), Decimal("0")),
            sum((ln.credit for ln in entry.lines), Decimal("0")),
        )
        candidates = items_by_id.get(entry.id, [])

        if not candidates:
            msg = (
                f"Journal entry {entry.id} ({entry.entity}) omitted from Stage B LLM response; "
                "held for manual review (fail-safe)."
            )
            outcomes[entry.id] = VerifiedReviewOutcome(
                journal_id=entry.id,
                final_verdict="hold_for_review",
                risk_type="other",
                reason=msg,
                flags=["missing_llm_verdict"],
                verification_status="missing",
                verification_notes=["Omitted from LLM response"],
                source_ref=entry.source_ref,
            )
            continue

        if len(candidates) > 1:
            msg = (
                f"Stage B LLM returned {len(candidates)} conflicting review items for {entry.id}; "
                "held for manual review (fail-safe)."
            )
            _append_unique_issue(
                issues,
                Issue(
                    code="LLM_OUTPUT_ANOMALY",
                    file=entry_file,
                    line=entry_line,
                    entity=entry.entity,
                    amount_affected=amt,
                    currency=ccy,
                    action="flagged",
                    message=msg,
                ),
                entry.id,
            )
            outcomes[entry.id] = VerifiedReviewOutcome(
                journal_id=entry.id,
                final_verdict="hold_for_review",
                risk_type="other",
                reason=msg,
                flags=["duplicate_llm_verdict"],
                verification_status="failed_safe",
                verification_notes=["Multiple review items emitted for same journal_id"],
                source_ref=entry.source_ref,
            )
            continue

        item = candidates[0]
        clean_reason = sanitize_llm_reason(item.reason)
        notes: list[str] = []
        flags: list[str] = []
        status: Literal["verified", "overridden", "hallucination_flagged", "failed_safe", "missing"] = "verified"
        final_verdict: Literal["approve", "hold_for_review"] = item.verdict
        risk_type = item.risk_type

        # 2a. Enforce verdict <-> risk_type and rationale consistency.
        if final_verdict == "approve" and risk_type != "none":
            final_verdict = "hold_for_review"
            status = "overridden"
            flags.extend(["llm_verdict_overridden", risk_type])
            notes.append(f"Overrode approve verdict because risk_type='{risk_type}'.")
            _append_unique_issue(
                issues,
                Issue(
                    code="LLM_OUTPUT_ANOMALY",
                    file=entry_file,
                    line=entry_line,
                    entity=entry.entity,
                    amount_affected=amt,
                    currency=ccy,
                    action="flagged",
                    message=(
                        f"Journal entry {entry.id} had inconsistent LLM output "
                        f"(verdict='approve' with risk_type='{risk_type}'); held for review."
                    ),
                ),
                entry.id,
            )
        elif final_verdict == "approve" and _CONTRADICTION_RE.search(clean_reason):
            final_verdict = "hold_for_review"
            status = "overridden"
            flags.extend(["llm_verdict_overridden", "contradictory_rationale"])
            notes.append("Overrode approve verdict because rationale indicates a hold/risk condition.")
            _append_unique_issue(
                issues,
                Issue(
                    code="LLM_OUTPUT_ANOMALY",
                    file=entry_file,
                    line=entry_line,
                    entity=entry.entity,
                    amount_affected=amt,
                    currency=ccy,
                    action="flagged",
                    message=(
                        f"Journal entry {entry.id} LLM approval contradicted its own rationale "
                        f"('{clean_reason}'); held for review."
                    ),
                ),
                entry.id,
            )

        # 2b. Traceability: verify cited journal IDs exist in the dataset.
        cited_entries: list[JournalEntry] = []
        hallucinated_reasons: list[str] = []
        if id_regex is not None:
            for cited_id in dict.fromkeys(id_regex.findall(clean_reason)):
                if cited_id not in all_entries_by_id:
                    hallucinated_reasons.append(f"cited non-existent journal ID '{cited_id}'")
                elif cited_id != entry.id:
                    cited_entries.append(all_entries_by_id[cited_id])

        # 2c. Grounding: verify cited monetary amounts belong to entry or cited counterparts.
        grounded_amounts = _entry_valid_amounts(entry)
        for related in cited_entries:
            grounded_amounts |= _entry_valid_amounts(related)

        for amt_match in _MONETARY_AMOUNT_RE.findall(clean_reason):
            raw_num = amt_match.replace(",", "")
            try:
                parsed_num = Decimal(raw_num).normalize()
            except InvalidOperation:
                continue
            if parsed_num not in grounded_amounts:
                hallucinated_reasons.append(f"cited ungrounded monetary amount '{amt_match}'")

        # 2d. Grounding: verify explicitly cited account codes exist in entry, counterparts, or CoA/mappings.
        grounded_accounts = _entry_valid_accounts(
            entry, coa_by_code, coa_norm, map_exact_by_entity, map_norm_by_entity
        )
        for related in cited_entries:
            grounded_accounts |= _entry_valid_accounts(
                related, coa_by_code, coa_norm, map_exact_by_entity, map_norm_by_entity
            )
        source_text_upper = " ".join(
            [entry.description, entry.prepared_by, *(ln.memo or "" for ln in entry.lines)]
        ).upper()

        for grp1, grp2 in _EXPLICIT_ACCOUNT_RE.findall(clean_reason):
            tok = (grp1 or grp2).strip()
            tok_upper = tok.upper()
            is_code_like = any(ch.isdigit() for ch in tok) or bool(
                re.match(r"^[A-Z]{2,5}-[A-Z0-9-]{2,}$", tok)
            )
            if not is_code_like:
                continue
            if (
                tok_upper not in grounded_accounts
                and _strip_leading_zeros(tok_upper) not in grounded_accounts
                and tok_upper not in source_text_upper
            ):
                hallucinated_reasons.append(f"cited ungrounded account '{tok}'")

        if hallucinated_reasons:
            final_verdict = "hold_for_review"
            status = "hallucination_flagged"
            if risk_type == "none":
                risk_type = "other"
            flags.extend(["llm_hallucination", "llm_verdict_overridden"])
            detail = "; ".join(hallucinated_reasons)
            notes.append(f"Hallucination check failed: {detail}.")
            _append_unique_issue(
                issues,
                Issue(
                    code="LLM_HALLUCINATION_DETECTED",
                    file=entry_file,
                    line=entry_line,
                    entity=entry.entity,
                    amount_affected=amt,
                    currency=ccy,
                    action="flagged",
                    message=(
                        f"Stage B LLM rationale for {entry.id} failed grounding verification "
                        f"({detail}); held for manual review."
                    ),
                ),
                entry.id,
            )

        if final_verdict == "hold_for_review" and not flags:
            flags.append(risk_type if risk_type != "none" else "held_for_review")

        outcomes[entry.id] = VerifiedReviewOutcome(
            journal_id=entry.id,
            final_verdict=final_verdict,
            risk_type=risk_type,
            reason=clean_reason if not hallucinated_reasons else f"{clean_reason} [Held: {'; '.join(hallucinated_reasons)}]",
            flags=list(dict.fromkeys(flags)),
            verification_status=status,
            verification_notes=notes,
            source_ref=entry.source_ref,
            related_source_refs=[rel.source_ref for rel in cited_entries],
        )

    # 3. Zero-Trust Deterministic Shadow Semantic Verifier on LLM-approved entries.
    #    Guarantees that even if a prompt injection succeeded, duplicates/anomalies/invalid entries cannot post.
    exact_groups: dict[tuple[str, str, tuple[tuple[str, Decimal, Decimal], ...]], list[JournalEntry]] = defaultdict(list)
    near_groups: dict[tuple[str, tuple[tuple[str, Decimal, Decimal], ...]], list[JournalEntry]] = defaultdict(list)

    for entry in stage_a_passed:
        lines_sig = tuple(
            sorted(
                (
                    _canonical_group_code(
                        ln.account,
                        entry.entity,
                        coa_by_code,
                        coa_norm,
                        map_exact_by_entity,
                        map_norm_by_entity,
                    )
                    or ln.account,
                    ln.debit,
                    ln.credit,
                )
                for ln in entry.lines
            )
        )
        exact_groups[(entry.entity, entry.date.isoformat(), lines_sig)].append(entry)
        near_groups[(entry.entity, lines_sig)].append(entry)

    # Build deterministic duplicate mapping: for any group with >=2 matching entries,
    # if more than 1 entry is currently approved, override subsequent approved duplicates to hold_for_review.
    duplicate_override_reason: dict[str, str] = {}
    for group_entries in near_groups.values():
        if len(group_entries) < 2:
            continue
        approved_in_group = [
            e for e in group_entries if outcomes[e.id].final_verdict == "approve"
        ]
        if len(approved_in_group) <= 1:
            continue
        anchor = approved_in_group[0]
        anchor_tokens = _desc_tokens(anchor.description)
        for candidate in approved_in_group[1:]:
            cand_tokens = _desc_tokens(candidate.description)
            same_date = anchor.date == candidate.date
            overlap = anchor_tokens & cand_tokens
            if same_date and (overlap or anchor.description.lower() == candidate.description.lower()):
                duplicate_override_reason[candidate.id] = (
                    f"Deterministic duplicate check overrode LLM approval: matches {anchor.id} "
                    f"({anchor.source_ref}, same entity {candidate.entity}, date {candidate.date.isoformat()}, "
                    f"canonical accounts/amounts, prepared by {anchor.prepared_by} vs {candidate.prepared_by})."
                )
            elif len(overlap) >= 2:
                duplicate_override_reason[candidate.id] = (
                    f"Deterministic near-duplicate check overrode LLM approval: matches {anchor.id} "
                    f"({anchor.source_ref}, same entity {candidate.entity} and canonical accounts/amounts)."
                )

    for entry in stage_a_passed:
        outcome = outcomes[entry.id]
        if outcome.final_verdict != "approve":
            continue

        entry_file, entry_line = _split_source_ref(entry.source_ref)
        ccy = entity_ccy.get(entry.entity)
        amt = max(
            sum((ln.debit for ln in entry.lines), Decimal("0")),
            sum((ln.credit for ln in entry.lines), Decimal("0")),
        )

        override_reason: str | None = None
        override_risk = "other"

        inv_err = _passes_stage_a_invariants(
            entry,
            period_start=period_start,
            period_end=period_end,
            coa_by_code=coa_by_code,
            coa_norm=coa_norm,
            map_exact_by_entity=map_exact_by_entity,
            map_norm_by_entity=map_norm_by_entity,
            blocked_ids=blocked_ids,
        )
        if inv_err is not None:
            override_reason = f"Post-LLM invariant re-check failed: {inv_err}"
        elif entry.id in duplicate_override_reason:
            override_reason = duplicate_override_reason[entry.id]
            override_risk = "duplicate"
        else:
            cutoff_err = _detect_cutoff_or_reversal_anomaly(
                entry,
                period_start_year=period_start.year,
                period_end_year=period_end.year,
            )
            if cutoff_err is not None:
                override_reason = cutoff_err
                override_risk = "cutoff_or_period"

        if override_reason is not None:
            _append_unique_issue(
                issues,
                Issue(
                    code="LLM_VERDICT_OVERRIDDEN",
                    file=entry_file,
                    line=entry_line,
                    entity=entry.entity,
                    amount_affected=amt,
                    currency=ccy,
                    action="flagged",
                    message=f"Journal entry {entry.id}: {override_reason}",
                ),
                entry.id,
            )
            outcomes[entry.id] = VerifiedReviewOutcome(
                journal_id=entry.id,
                final_verdict="hold_for_review",
                risk_type=override_risk,
                reason=override_reason,
                flags=["llm_verdict_overridden", override_risk],
                verification_status="overridden",
                verification_notes=[*outcome.verification_notes, override_reason],
                source_ref=entry.source_ref,
                related_source_refs=outcome.related_source_refs,
            )

    return outcomes
