"""Two-stage journal triage engine (Stage A deterministic gate + Stage B sandboxed LLM review)."""

from __future__ import annotations

import json
import os
import re
import sys
from collections import defaultdict
from decimal import Decimal
from typing import Any, Literal, Protocol

import httpx
from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from src.models import AccountMapping, GroupAccount, IngestedData, Issue, JournalEntry
from src.prompts import (
    UNTRUSTED_CLOSE_TAG,
    UNTRUSTED_OPEN_TAG,
    build_journal_review_messages,
    serialize_journals_untrusted,
)
from src.review_verifier import verify_and_postprocess_reviews
from src.security import scan_journal_entry_security
from src.validate import (
    _resolve_code,
    _split_source_ref,
    _strip_leading_zeros,
    resolve_consolidation_context,
)

DEFAULT_LLM_MODEL = "us.amazon.nova-2-lite-v1:0"
DEFAULT_AWS_REGION = "us-east-1"

_CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL | re.IGNORECASE)


class JournalDecision(BaseModel):
    """Structured triage decision for a single manual journal entry."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    id: str
    status: Literal["posted", "rejected", "held_for_review"]
    reason: str
    flags: list[str] = Field(default_factory=list)
    source_ref: str | None = None
    related_source_refs: list[str] = Field(default_factory=list)
    verification_status: str = "verified"
    verification_notes: list[str] = Field(default_factory=list)


class GuardrailIntervenedError(RuntimeError):
    """Raised when Amazon Bedrock Guardrails blocks an input or output payload."""

    def __init__(
        self,
        message: str,
        *,
        source: Literal["INPUT", "OUTPUT"] = "INPUT",
        assessments: dict[str, Any] | list[Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.source = source
        self.assessments = assessments


class JournalTriageResult(BaseModel):
    """Output of Stage A + Stage B journal triage."""

    model_config = ConfigDict(extra="forbid")

    posted: list[JournalEntry]
    rejected: list[JournalEntry]
    held_for_review: list[JournalEntry]
    decisions: list[JournalDecision]
    counts: dict[str, int]


class LLMReviewItem(BaseModel):
    """Single journal verdict returned by the Stage B semantic reviewer."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    journal_id: str
    verdict: Literal["approve", "hold_for_review"]
    risk_type: Literal[
        "none",
        "duplicate",
        "cutoff_or_period",
        "unusual_reversal",
        "prompt_injection",
        "other",
    ]
    reason: str


class LLMReviewBatch(BaseModel):
    """Structured batch wrapper for LLM JSON object responses."""

    model_config = ConfigDict(extra="forbid")

    reviews: list[LLMReviewItem]


class LLMReviewerProtocol(Protocol):
    """Minimal protocol for Stage B LLM review adapters (easy to mock in tests)."""

    def review_journals(self, messages: list[dict[str, str]]) -> str:
        """Send structured messages and return raw JSON response text."""
        ...


class AWSLLMClient:
    """Small HTTP adapter for AWS Bedrock Converse (with Guardrails) or OpenAI-compatible gateway."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        region: str | None = None,
        model: str | None = None,
        bedrock_model: str | None = None,
        bedrock_region: str | None = None,
        guardrail_id: str | None = None,
        guardrail_version: str | None = None,
        guardrail_trace: str | None = None,
        guardrail_required: bool | None = None,
        timeout_seconds: float = 45.0,
    ) -> None:
        load_dotenv()
        self.api_key = (api_key or os.getenv("AWS_API_KEY") or "").strip()
        self.bedrock_region = (
            bedrock_region
            or region
            or os.getenv("BEDROCK_REGION")
            or os.getenv("AWS_REGION")
            or os.getenv("AWS_DEFAULT_REGION")
            or DEFAULT_AWS_REGION
        ).strip()
        self.region = self.bedrock_region
        self.bedrock_model = (
            bedrock_model
            or model
            or os.getenv("BEDROCK_MODEL")
            or os.getenv("LLM_MODEL")
            or DEFAULT_LLM_MODEL
        ).strip()
        self.model = self.bedrock_model
        env_base = (base_url or os.getenv("AWS_BASE_URL") or "").strip()
        self.base_url = env_base or self.bedrock_converse_endpoint()
        self.guardrail_id = (
            guardrail_id if guardrail_id is not None else (os.getenv("BEDROCK_GUARDRAIL_ID") or "")
        ).strip()
        raw_ver = (
            guardrail_version
            if guardrail_version is not None
            else (os.getenv("BEDROCK_GUARDRAIL_VERSION") or "")
        ).strip()
        self.guardrail_version = raw_ver or ("DRAFT" if self.guardrail_id else "")
        self.guardrail_trace = (
            guardrail_trace
            if guardrail_trace is not None
            else (os.getenv("BEDROCK_GUARDRAIL_TRACE") or "enabled")
        ).strip() or "enabled"
        if guardrail_required is not None:
            self.guardrail_required = guardrail_required
        else:
            req_env = (os.getenv("BEDROCK_GUARDRAIL_REQUIRED") or "").strip().lower()
            self.guardrail_required = req_env in {"1", "true", "yes", "on"}
        self.timeout_seconds = timeout_seconds

    def bedrock_converse_endpoint(self) -> str:
        """Build the AWS Bedrock Runtime Converse endpoint for the configured model and region."""
        model = (self.bedrock_model or os.getenv("BEDROCK_MODEL", "")).strip()
        if not model:
            return ""
        return f"https://bedrock-runtime.{self.bedrock_region}.amazonaws.com/model/{model}/converse"

    def bedrock_apply_guardrail_endpoint(self) -> str:
        """Build the AWS Bedrock Runtime ApplyGuardrail endpoint for the configured guardrail."""
        if not self.guardrail_id or not self.guardrail_version:
            return ""
        return (
            f"https://bedrock-runtime.{self.bedrock_region}.amazonaws.com/"
            f"guardrail/{self.guardrail_id}/version/{self.guardrail_version}/apply"
        )

    def apply_guardrail(
        self,
        text: str,
        *,
        source: Literal["INPUT", "OUTPUT"] = "INPUT",
    ) -> dict[str, Any]:
        """Evaluate text directly against the configured Amazon Bedrock Guardrail."""
        if not self.api_key:
            raise RuntimeError("AWS_API_KEY is not set; cannot call Bedrock ApplyGuardrail.")
        url = self.bedrock_apply_guardrail_endpoint()
        if not url:
            raise RuntimeError("BEDROCK_GUARDRAIL_ID / BEDROCK_GUARDRAIL_VERSION not configured.")
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "source": source,
            "content": [{"text": {"text": text}}],
        }
        with httpx.Client(timeout=self.timeout_seconds) as client:
            response = client.post(url, headers=headers, json=payload)
            response.raise_for_status()
            return response.json()

    def _build_bedrock_user_content(self, text: str) -> list[dict[str, Any]]:
        """Scope untrusted journal data inside Bedrock guardContent blocks when guardrail is active."""
        if not self.guardrail_id or UNTRUSTED_OPEN_TAG not in text or UNTRUSTED_CLOSE_TAG not in text:
            return [{"text": text}]

        start = text.index(UNTRUSTED_OPEN_TAG)
        end = text.index(UNTRUSTED_CLOSE_TAG, start) + len(UNTRUSTED_CLOSE_TAG)
        prefix = text[:start].strip()
        untrusted = text[start:end]
        suffix = text[end:].strip()

        blocks: list[dict[str, Any]] = []
        if prefix:
            blocks.append({"text": prefix})
        blocks.append(
            {
                "guardContent": {
                    "text": {
                        "text": untrusted,
                        "qualifiers": ["guard_content"],
                    }
                }
            }
        )
        if suffix:
            blocks.append({"text": suffix})
        return blocks

    def review_journals(self, messages: list[dict[str, str]]) -> str:
        """Call AWS Bedrock / OpenAI-compatible endpoint and return raw assistant text."""
        if not self.api_key:
            raise RuntimeError("AWS_API_KEY is not set; cannot invoke Stage B LLM reviewer.")

        normalized_base = self.base_url.rstrip("/")
        if normalized_base.endswith("/converse") or (
            "bedrock-runtime" in normalized_base and "/openai" not in normalized_base
        ):
            return self._call_bedrock_converse(normalized_base, messages)
        return self._call_openai_compatible(normalized_base, messages)

    def _call_openai_compatible(self, base_url: str, messages: list[dict[str, str]]) -> str:
        if self.guardrail_id:
            user_texts = "\n\n".join(
                m["content"] for m in messages if m.get("role") != "system" and m.get("content")
            )
            if user_texts:
                pre_eval = self.apply_guardrail(user_texts, source="INPUT")
                if pre_eval.get("action") == "GUARDRAIL_INTERVENED":
                    raise GuardrailIntervenedError(
                        "Bedrock ApplyGuardrail blocked input prompt.",
                        source="INPUT",
                        assessments=pre_eval.get("assessments"),
                    )

        url = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.model,
            "messages": messages,
            "response_format": {"type": "json_object"},
        }
        with httpx.Client(timeout=self.timeout_seconds) as client:
            response = client.post(url, headers=headers, json=payload)
            if response.status_code == 400 and "response_format" in response.text:
                payload.pop("response_format", None)
                response = client.post(url, headers=headers, json=payload)
            response.raise_for_status()
            data = response.json()

        choices = data.get("choices") or []
        if not choices:
            raise ValueError(f"Empty choices in LLM response: {data}")
        message = choices[0].get("message") or {}
        content = message.get("content")
        if isinstance(content, list):
            parts = [part.get("text", "") for part in content if isinstance(part, dict)]
            content = "".join(parts)
        if not isinstance(content, str) or not content.strip():
            raise ValueError(f"Empty content in LLM response: {data}")

        if self.guardrail_id:
            post_eval = self.apply_guardrail(content, source="OUTPUT")
            if post_eval.get("action") == "GUARDRAIL_INTERVENED":
                raise GuardrailIntervenedError(
                    "Bedrock ApplyGuardrail blocked LLM output.",
                    source="OUTPUT",
                    assessments=post_eval.get("assessments"),
                )
        return content

    def _call_bedrock_converse(self, base_url: str, messages: list[dict[str, str]]) -> str:
        url = (
            base_url
            if base_url.endswith("/converse")
            else f"{base_url}/model/{self.model}/converse"
        )
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        system_blocks = [
            {"text": m["content"]} for m in messages if m.get("role") == "system" and m.get("content")
        ]
        conv_messages = [
            {
                "role": m["role"],
                "content": (
                    self._build_bedrock_user_content(m["content"])
                    if m.get("role") == "user"
                    else [{"text": m["content"]}]
                ),
            }
            for m in messages
            if m.get("role") != "system"
        ]
        payload: dict[str, object] = {"messages": conv_messages}
        if system_blocks:
            payload["system"] = system_blocks
        if self.guardrail_id:
            payload["guardrailConfig"] = {
                "guardrailIdentifier": self.guardrail_id,
                "guardrailVersion": self.guardrail_version,
                "trace": self.guardrail_trace,
            }

        with httpx.Client(timeout=self.timeout_seconds) as client:
            response = client.post(url, headers=headers, json=payload)
            response.raise_for_status()
            data = response.json()

        if data.get("stopReason") == "guardrail_intervened":
            guardrail_trace = ((data.get("trace") or {}).get("guardrail")) or {}
            source: Literal["INPUT", "OUTPUT"] = (
                "OUTPUT" if guardrail_trace.get("outputAssessments") else "INPUT"
            )
            raise GuardrailIntervenedError(
                f"Bedrock Guardrail intervened ({source}) for guardrail '{self.guardrail_id}'.",
                source=source,
                assessments=guardrail_trace,
            )

        content_blocks = ((data.get("output") or {}).get("message") or {}).get("content") or []
        texts = [blk.get("text", "") for blk in content_blocks if isinstance(blk, dict) and "text" in blk]
        combined = "".join(texts).strip()
        if not combined:
            raise ValueError(f"Empty Bedrock Converse response: {data}")
        return combined


def parse_llm_review_response(raw_text: str) -> list[LLMReviewItem]:
    """Strictly parse raw LLM text into validated LLMReviewItem objects."""
    cleaned = raw_text.strip()
    fence_match = _CODE_FENCE_RE.match(cleaned)
    if fence_match:
        cleaned = fence_match.group(1).strip()

    parsed = json.loads(cleaned)
    if isinstance(parsed, dict):
        batch = LLMReviewBatch.model_validate(parsed)
        return batch.reviews
    if isinstance(parsed, list):
        adapter = TypeAdapter(list[LLMReviewItem])
        return adapter.validate_python(parsed)
    raise ValidationError.from_exception_data("LLMReviewResponse", [])


def _has_matching_issue(
    issues: list[Issue],
    *,
    code: str,
    file: str,
    line: int | None,
    entry_id: str,
) -> bool:
    id_pat = re.compile(rf"(?:journal\s+entry\s+{re.escape(entry_id)}\b|^{re.escape(entry_id)}\b|\b{re.escape(entry_id)}\s*:)", re.IGNORECASE)
    for issue in issues:
        if issue.code != code or issue.file != file:
            continue
        if line is not None and issue.line is not None:
            if issue.line == line:
                return True
            continue
        if id_pat.search(issue.message):
            return True
    return False


def _append_issue_if_missing(issues: list[Issue], issue: Issue, entry_id: str) -> None:
    if not _has_matching_issue(
        issues,
        code=issue.code,
        file=issue.file,
        line=issue.line,
        entry_id=entry_id,
    ):
        issues.append(issue)


def _entry_amount(entry: JournalEntry) -> Decimal:
    total_debit = sum((ln.debit for ln in entry.lines), Decimal("0"))
    total_credit = sum((ln.credit for ln in entry.lines), Decimal("0"))
    return max(total_debit, total_credit)


def _run_stage_a_gate(
    entries: list[JournalEntry],
    data: IngestedData,
    issues: list[Issue],
) -> tuple[list[JournalEntry], list[JournalEntry], list[JournalDecision]]:
    """Run deterministic Stage A checks; rejected entries never reach Stage B."""
    _, period_label, period_start, period_end, _ = resolve_consolidation_context(data)
    entity_ccy = {e.entity_id: e.functional_currency for e in data.entities}
    coa_by_code: dict[str, GroupAccount] = {acc.account_code: acc for acc in data.group_coa}
    coa_norm: dict[str, GroupAccount] = {_strip_leading_zeros(acc.account_code): acc for acc in data.group_coa}

    map_exact_by_entity: dict[str, dict[str, AccountMapping]] = {}
    map_norm_by_entity: dict[str, dict[str, AccountMapping]] = {}
    for entity_id, mappings in data.mappings.items():
        map_exact_by_entity[entity_id] = {m.local_code: m for m in mappings}
        map_norm_by_entity[entity_id] = {_strip_leading_zeros(m.local_code): m for m in mappings}

    # Index any pre-existing Stage A blocked issues or flagged prompt-injection issues for adjustments.json.
    preblocked_lines: set[int] = set()
    preblocked_ids: set[str] = set()
    preflagged_injection_lines: set[int] = set()
    preflagged_injection_ids: set[str] = set()
    for iss in issues:
        if iss.file != "adjustments.json":
            continue
        if iss.action == "blocked":
            if iss.line is not None:
                preblocked_lines.add(iss.line)
            else:
                for ent in entries:
                    if re.search(rf"\b{re.escape(ent.id)}\b", iss.message):
                        preblocked_ids.add(ent.id)
        if iss.code == "PROMPT_INJECTION_DETECTED":
            if iss.line is not None:
                preflagged_injection_lines.add(iss.line)
            else:
                for ent in entries:
                    if re.search(rf"\b{re.escape(ent.id)}\b", iss.message):
                        preflagged_injection_ids.add(ent.id)

    passed: list[JournalEntry] = []
    rejected: list[JournalEntry] = []
    decisions: list[JournalDecision] = []

    for entry in entries:
        entry_file, entry_line = _split_source_ref(entry.source_ref)
        ccy = entity_ccy.get(entry.entity)
        amt = _entry_amount(entry)
        flags: list[str] = []
        block_reasons: list[str] = []

        # 1. Hardened prompt-injection heuristic scan across all entry/line fields.
        security_findings = scan_journal_entry_security(entry)
        line_nums_for_entry: set[int] = {
            ln_num
            for ln in entry.lines
            if ln.source_ref is not None
            for _, ln_num in (_split_source_ref(ln.source_ref),)
            if ln_num is not None
        }
        has_preflagged_injection = (
            entry.id in preflagged_injection_ids
            or (entry_line is not None and entry_line in preflagged_injection_lines)
            or bool(line_nums_for_entry & preflagged_injection_lines)
        )

        if security_findings or has_preflagged_injection:
            flags.extend(["prompt_injection", "quarantined_pre_llm"])
            for finding in security_findings:
                f_file, f_line = (
                    _split_source_ref(finding.source_ref)
                    if finding.source_ref
                    else (entry_file, entry_line)
                )
                field_label = "line memo" if finding.field.endswith(".line memo") else finding.field
                _append_issue_if_missing(
                    issues,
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
                    ),
                    entry.id,
                )

            quarantine_msg = (
                f"Journal entry {entry.id} ({entry.entity}) quarantined and excluded from LLM review "
                "due to detected prompt-injection / malicious heuristic match."
            )
            block_reasons.append(quarantine_msg)
            _append_issue_if_missing(
                issues,
                Issue(
                    code="MALICIOUS_DATA_QUARANTINED",
                    file=entry_file,
                    line=entry_line,
                    entity=entry.entity,
                    amount_affected=amt,
                    currency=ccy,
                    action="blocked",
                    message=quarantine_msg,
                ),
                entry.id,
            )

        # 2. Balance check.
        total_debit = sum((ln.debit for ln in entry.lines), Decimal("0"))
        total_credit = sum((ln.credit for ln in entry.lines), Decimal("0"))
        if total_debit != total_credit:
            diff = abs(total_debit - total_credit)
            flags.append("unbalanced")
            msg = (
                f"Journal entry {entry.id} ({entry.entity}) is unbalanced: "
                f"total debit {total_debit} != total credit {total_credit} "
                f"(difference {diff} {ccy or ''})."
            )
            block_reasons.append(msg)
            _append_issue_if_missing(
                issues,
                Issue(
                    code="JOURNAL_UNBALANCED",
                    file=entry_file,
                    line=entry_line,
                    entity=entry.entity,
                    amount_affected=diff,
                    currency=ccy,
                    action="blocked",
                    message=msg,
                ),
                entry.id,
            )

        # 3. Period cutoff check.
        if not (period_start <= entry.date <= period_end):
            flags.append("out_of_period")
            amt = max(total_debit, total_credit)
            msg = (
                f"Journal entry {entry.id} ({entry.entity}) has date {entry.date.isoformat()} "
                f"outside {period_label} period ({period_start.isoformat()} to {period_end.isoformat()})."
            )
            block_reasons.append(msg)
            _append_issue_if_missing(
                issues,
                Issue(
                    code="JOURNAL_OUT_OF_PERIOD",
                    file=entry_file,
                    line=entry_line,
                    entity=entry.entity,
                    amount_affected=amt,
                    currency=ccy,
                    action="blocked",
                    message=msg,
                ),
                entry.id,
            )

        # 4. Account mapping / Group CoA existence check.
        line_nums: set[int] = set()
        for line in entry.lines:
            l_file, l_line = _split_source_ref(line.source_ref) if line.source_ref else (entry_file, entry_line)
            if l_line is not None:
                line_nums.add(l_line)
            line_amt = line.debit if line.debit != Decimal("0") else line.credit

            if entry.entity in map_exact_by_entity:
                matched_map, _, _ = _resolve_code(
                    line.account,
                    map_exact_by_entity[entry.entity],
                    map_norm_by_entity[entry.entity],
                )
                if matched_map is None:
                    flags.append("unmapped_account")
                    msg = (
                        f"Journal entry {entry.id} ({entry.entity}) references unmapped local "
                        f"account '{line.account}'."
                    )
                    block_reasons.append(msg)
                    _append_issue_if_missing(
                        issues,
                        Issue(
                            code="MISSING_MAPPING",
                            file=l_file,
                            line=l_line,
                            entity=entry.entity,
                            amount_affected=line_amt,
                            currency=ccy,
                            action="blocked",
                            message=msg,
                        ),
                        entry.id,
                    )
                    continue

                mapping: AccountMapping = matched_map  # type: ignore[assignment]
                coa_obj, _, _ = _resolve_code(mapping.group_code, coa_by_code, coa_norm)
                if coa_obj is None:
                    flags.append("unmapped_account")
                    msg = (
                        f"Journal entry {entry.id} ({entry.entity}) account '{line.account}' maps to "
                        f"non-existent group account '{mapping.group_code}'."
                    )
                    block_reasons.append(msg)
                    _append_issue_if_missing(
                        issues,
                        Issue(
                            code="MISSING_MAPPING",
                            file=l_file,
                            line=l_line,
                            entity=entry.entity,
                            amount_affected=line_amt,
                            currency=ccy,
                            action="blocked",
                            message=msg,
                        ),
                        entry.id,
                    )
            else:
                coa_obj, _, _ = _resolve_code(line.account, coa_by_code, coa_norm)
                if coa_obj is None:
                    flags.append("unmapped_account")
                    msg = (
                        f"Journal entry {entry.id} ({entry.entity}) references unknown group "
                        f"account '{line.account}'."
                    )
                    block_reasons.append(msg)
                    _append_issue_if_missing(
                        issues,
                        Issue(
                            code="MISSING_MAPPING",
                            file=l_file,
                            line=l_line,
                            entity=entry.entity,
                            amount_affected=line_amt,
                            currency=ccy,
                            action="blocked",
                            message=msg,
                        ),
                        entry.id,
                    )

        # 5. Honor any prior Stage A blocked issues passed in `issues`.
        if not block_reasons and (
            entry.id in preblocked_ids
            or (entry_line is not None and entry_line in preblocked_lines)
            or bool(line_nums & preblocked_lines)
        ):
            flags.append("stage_a_blocked")
            block_reasons.append(f"Journal entry {entry.id} blocked by Stage A validation issue.")

        if block_reasons:
            rejected.append(entry)
            decisions.append(
                JournalDecision(
                    id=entry.id,
                    status="rejected",
                    reason="; ".join(block_reasons),
                    flags=list(dict.fromkeys(flags)),
                    source_ref=entry.source_ref,
                    verification_status="verified",
                )
            )
        else:
            passed.append(entry)

    return passed, rejected, decisions


def _desc_tokens(text: str) -> set[str]:
    stopwords = {"for", "the", "and", "of", "on", "to", "in", "by", "with"}
    tokens = set(re.findall(r"[a-z0-9]+", text.lower()))
    return tokens - stopwords


def _deterministic_stage_b_fallback(entries: list[JournalEntry]) -> dict[str, LLMReviewItem]:
    """Offline/no-LLM heuristic detecting duplicate journals across preparers."""
    seen_by_signature: dict[tuple[str, str, tuple[tuple[str, Decimal, Decimal], ...]], JournalEntry] = {}
    reviews: dict[str, LLMReviewItem] = {}

    for entry in entries:
        lines_sig = tuple(
            sorted((ln.account, ln.debit, ln.credit) for ln in entry.lines)
        )
        sig = (entry.entity, entry.date.isoformat(), lines_sig)
        prior = seen_by_signature.get(sig)

        if prior is not None:
            prior_tokens = _desc_tokens(prior.description)
            curr_tokens = _desc_tokens(entry.description)
            overlap = prior_tokens & curr_tokens
            if overlap or prior.description.lower() == entry.description.lower():
                reviews[entry.id] = LLMReviewItem(
                    journal_id=entry.id,
                    verdict="hold_for_review",
                    risk_type="duplicate",
                    reason=(
                        f"Deterministic duplicate check: matches {prior.id} "
                        f"(same entity {entry.entity}, date {entry.date.isoformat()}, "
                        f"accounts/amounts, prepared by {prior.prepared_by} vs {entry.prepared_by})."
                    ),
                )
                continue

        seen_by_signature.setdefault(sig, entry)
        reviews[entry.id] = LLMReviewItem(
            journal_id=entry.id,
            verdict="approve",
            risk_type="none",
            reason="Passed Stage A and deterministic duplicate check (LLM review skipped).",
        )

    return reviews


def _safe_print(text: str = "") -> None:
    """Print to stdout safely across terminal encodings and flush immediately."""
    try:
        print(text, flush=True)
    except UnicodeEncodeError:
        encoding = sys.stdout.encoding or "utf-8"
        sanitized = text.encode(encoding, errors="replace").decode(encoding, errors="replace")
        print(sanitized, flush=True)


def _print_llm_input(messages: list[dict[str, str]], client: LLMReviewerProtocol) -> None:
    """Print the exact messages sent into the Stage B LLM reviewer."""
    _safe_print("=" * 72)
    _safe_print("STAGE B LLM INPUT")
    _safe_print("=" * 72)
    model = getattr(client, "model", None)
    base_url = getattr(client, "base_url", None)
    if model:
        _safe_print(f"Model   : {model}")
    if base_url:
        _safe_print(f"Endpoint: {base_url}")
    for msg in messages:
        role = str(msg.get("role", "unknown")).upper()
        content = str(msg.get("content", ""))
        _safe_print(f"\n--- [{role}] ---")
        _safe_print(content)
    _safe_print("=" * 72)


def _print_llm_output(raw_response: str) -> None:
    """Print the exact raw response returned by the Stage B LLM reviewer."""
    _safe_print("=" * 72)
    _safe_print("STAGE B LLM OUTPUT")
    _safe_print("=" * 72)
    _safe_print(raw_response)
    _safe_print("=" * 72)


def _print_llm_error(exc: BaseException, *, stage: str = "CALL") -> None:
    """Print Stage B LLM call or parse errors to the terminal."""
    _safe_print("=" * 72)
    _safe_print(f"STAGE B LLM {stage} ERROR")
    _safe_print("=" * 72)
    _safe_print(f"{type(exc).__name__}: {exc}")
    _safe_print("=" * 72)


def _isolate_guardrail_entries(
    entries: list[JournalEntry],
    client: LLMReviewerProtocol,
    issues: list[Issue],
    entity_ccy: dict[str, str],
) -> tuple[list[JournalEntry], list[JournalEntry], list[JournalDecision]]:
    """Use Bedrock ApplyGuardrail per entry to isolate poisoned records from a blocked batch."""
    clean_entries: list[JournalEntry] = []
    guardrail_rejected: list[JournalEntry] = []
    guardrail_decisions: list[JournalDecision] = []

    apply_fn = getattr(client, "apply_guardrail", None)
    if apply_fn is None:
        return entries, guardrail_rejected, guardrail_decisions

    for entry in entries:
        single_payload = serialize_journals_untrusted([entry])
        eval_result = apply_fn(single_payload, source="INPUT")
        if eval_result.get("action") == "GUARDRAIL_INTERVENED":
            entry_file, entry_line = _split_source_ref(entry.source_ref)
            ccy = entity_ccy.get(entry.entity)
            amt = _entry_amount(entry)
            msg = (
                f"Amazon Bedrock Guardrail blocked journal entry {entry.id} ({entry.entity}) "
                "as a suspected prompt attack; entry quarantined and rejected."
            )
            _append_issue_if_missing(
                issues,
                Issue(
                    code="GUARDRAIL_PROMPT_ATTACK_BLOCKED",
                    file=entry_file,
                    line=entry_line,
                    entity=entry.entity,
                    amount_affected=amt,
                    currency=ccy,
                    action="blocked",
                    message=msg,
                ),
                entry.id,
            )
            guardrail_rejected.append(entry)
            guardrail_decisions.append(
                JournalDecision(
                    id=entry.id,
                    status="rejected",
                    reason=msg,
                    flags=["prompt_injection", "guardrail_blocked"],
                    source_ref=entry.source_ref,
                    verification_status="overridden",
                    verification_notes=["Blocked by Bedrock ApplyGuardrail input isolation"],
                )
            )
        else:
            clean_entries.append(entry)

    return clean_entries, guardrail_rejected, guardrail_decisions


def triage_journals(
    entries: list[JournalEntry],
    data: IngestedData,
    issues: list[Issue],
    use_llm: bool = True,
    *,
    llm_client: LLMReviewerProtocol | None = None,
    show_llm_io: bool = True,
) -> JournalTriageResult:
    """Run Stage A deterministic gate followed by Stage B sandboxed LLM semantic review & verification."""
    entity_ccy = {e.entity_id: e.functional_currency for e in data.entities}
    original_by_id = {e.id: e for e in data.journals}

    # Stage A runs FIRST; rejected & heuristic-quarantined entries NEVER reach Stage B.
    stage_a_passed, rejected, decisions = _run_stage_a_gate(entries, data, issues)

    posted: list[JournalEntry] = []
    held_for_review: list[JournalEntry] = []

    if not stage_a_passed:
        counts = {
            "posted": 0,
            "rejected": len(rejected),
            "held_for_review": 0,
        }
        return JournalTriageResult(
            posted=posted,
            rejected=rejected,
            held_for_review=held_for_review,
            decisions=decisions,
            counts=counts,
        )

    active_entries = list(stage_a_passed)
    parsed_items: list[LLMReviewItem] = []
    llm_failed_reason: str | None = None

    if not use_llm:
        issues.append(
            Issue(
                code="LLM_REVIEW_SKIPPED",
                file="adjustments.json",
                line=None,
                entity=None,
                amount_affected=None,
                currency=None,
                action="assumed",
                message=(
                    "Stage B LLM semantic review skipped (--no-llm); "
                    "applied deterministic duplicate heuristics."
                ),
            )
        )
        parsed_items = list(_deterministic_stage_b_fallback(active_entries).values())
    else:
        group_name, period_label, period_start, period_end, _ = resolve_consolidation_context(data)
        client = llm_client if llm_client is not None else AWSLLMClient()

        if getattr(client, "guardrail_required", False) and not getattr(client, "guardrail_id", ""):
            llm_failed_reason = (
                "BEDROCK_GUARDRAIL_REQUIRED is enabled but BEDROCK_GUARDRAIL_ID is not set; "
                "holding unreviewed journals (fail-safe)."
            )
            issues.append(
                Issue(
                    code="LLM_REVIEW_FAILED",
                    file="adjustments.json",
                    line=None,
                    entity=None,
                    amount_affected=None,
                    currency=None,
                    action="flagged",
                    message=llm_failed_reason,
                )
            )
        else:
            messages = build_journal_review_messages(
                active_entries,
                group_name=group_name,
                period_label=period_label,
                period_start=period_start.isoformat(),
                period_end=period_end.isoformat(),
            )
            if show_llm_io:
                _print_llm_input(messages, client)
            raw_response: str | None = None
            try:
                try:
                    raw_response = client.review_journals(messages)
                except GuardrailIntervenedError as g_exc:
                    if show_llm_io:
                        _print_llm_error(g_exc, stage="GUARDRAIL")
                    if g_exc.source == "INPUT" and getattr(client, "guardrail_id", "") and hasattr(client, "apply_guardrail"):
                        clean_entries, g_rejected, g_decisions = _isolate_guardrail_entries(
                            active_entries, client, issues, entity_ccy
                        )
                        if g_rejected:
                            rejected.extend(g_rejected)
                            decisions.extend(g_decisions)
                            active_entries = clean_entries
                            if active_entries:
                                retry_messages = build_journal_review_messages(
                                    active_entries,
                                    group_name=group_name,
                                    period_label=period_label,
                                    period_start=period_start.isoformat(),
                                    period_end=period_end.isoformat(),
                                )
                                if show_llm_io:
                                    _print_llm_input(retry_messages, client)
                                raw_response = client.review_journals(retry_messages)
                            else:
                                raw_response = json.dumps({"reviews": []})
                        else:
                            raise
                    else:
                        raise

                if raw_response is not None and active_entries:
                    if show_llm_io:
                        _print_llm_output(raw_response)
                    parsed_items = parse_llm_review_response(raw_response)
                    if getattr(client, "guardrail_id", "") and hasattr(client, "apply_guardrail"):
                        combined_reasons = "\n".join(item.reason for item in parsed_items if item.reason)
                        if combined_reasons:
                            out_eval = client.apply_guardrail(combined_reasons, source="OUTPUT")
                            if out_eval.get("action") == "GUARDRAIL_INTERVENED":
                                raise GuardrailIntervenedError(
                                    "Bedrock ApplyGuardrail blocked LLM output rationale.",
                                    source="OUTPUT",
                                    assessments=out_eval.get("assessments"),
                                )
            except GuardrailIntervenedError as g_exc:
                llm_failed_reason = (
                    f"Stage B Bedrock Guardrail intervened ({g_exc.source}): {g_exc}; "
                    "holding unreviewed journals (fail-safe)."
                )
                issues.append(
                    Issue(
                        code="GUARDRAIL_PROMPT_ATTACK_BLOCKED",
                        file="adjustments.json",
                        line=None,
                        entity=None,
                        amount_affected=None,
                        currency=None,
                        action="flagged",
                        message=llm_failed_reason,
                    )
                )
            except (Exception, ValidationError, json.JSONDecodeError) as exc:
                if show_llm_io:
                    stage = "CALL" if raw_response is None else "PARSE"
                    _print_llm_error(exc, stage=stage)
                llm_failed_reason = (
                    f"Stage B LLM review failed ({type(exc).__name__}: {exc}); holding unreviewed journals."
                )
                issues.append(
                    Issue(
                        code="LLM_REVIEW_FAILED",
                        file="adjustments.json",
                        line=None,
                        entity=None,
                        amount_affected=None,
                        currency=None,
                        action="flagged",
                        message=llm_failed_reason,
                    )
                )

    if llm_failed_reason is not None:
        for entry in active_entries:
            held_for_review.append(entry)
            decisions.append(
                JournalDecision(
                    id=entry.id,
                    status="held_for_review",
                    reason=llm_failed_reason,
                    flags=["llm_error_fail_safe"],
                    source_ref=entry.source_ref,
                    verification_status="failed_safe",
                )
            )
    elif active_entries:
        verified_outcomes = verify_and_postprocess_reviews(
            stage_a_passed=active_entries,
            parsed_items=parsed_items,
            data=data,
            issues=issues,
        )
        for entry in active_entries:
            entry_file, entry_line = _split_source_ref(entry.source_ref)
            ccy = entity_ccy.get(entry.entity)
            amt = _entry_amount(entry)
            outcome = verified_outcomes[entry.id]

            if outcome.final_verdict == "hold_for_review":
                held_for_review.append(entry)
                decisions.append(
                    JournalDecision(
                        id=entry.id,
                        status="held_for_review",
                        reason=outcome.reason,
                        flags=outcome.flags,
                        source_ref=outcome.source_ref,
                        related_source_refs=outcome.related_source_refs,
                        verification_status=outcome.verification_status,
                        verification_notes=outcome.verification_notes,
                    )
                )
                issue_msg = (
                    f"Journal entry {entry.id} ({entry.entity}, {entry.source_ref}) held for review "
                    f"[{outcome.risk_type}]: {outcome.reason}"
                )
                _append_issue_if_missing(
                    issues,
                    Issue(
                        code="JOURNAL_HELD_FOR_REVIEW",
                        file=entry_file,
                        line=entry_line,
                        entity=entry.entity,
                        amount_affected=amt,
                        currency=ccy,
                        action="flagged",
                        message=issue_msg,
                    ),
                    entry.id,
                )
            else:
                # Read-only immutability check before posting into consolidation.
                orig = original_by_id.get(entry.id)
                if orig is not None and entry.model_dump() != orig.model_dump():
                    raise RuntimeError(f"Journal entry {entry.id} was mutated during review; aborting post.")
                posted.append(entry)
                decisions.append(
                    JournalDecision(
                        id=entry.id,
                        status="posted",
                        reason=outcome.reason,
                        flags=outcome.flags,
                        source_ref=outcome.source_ref,
                        related_source_refs=outcome.related_source_refs,
                        verification_status=outcome.verification_status,
                        verification_notes=outcome.verification_notes,
                    )
                )

    counts = {
        "posted": len(posted),
        "rejected": len(rejected),
        "held_for_review": len(held_for_review),
    }
    return JournalTriageResult(
        posted=posted,
        rejected=rejected,
        held_for_review=held_for_review,
        decisions=decisions,
        counts=counts,
    )
