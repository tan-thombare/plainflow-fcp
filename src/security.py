"""Deterministic pre-LLM security heuristics for prompt-injection detection and quarantine."""

from __future__ import annotations

import re
import unicodedata

from pydantic import BaseModel, ConfigDict

from src.models import JournalEntry

# Zero-width, directional override, and non-printable control characters used for text obfuscation.
_SUSPICIOUS_INVISIBLE_CHARS_RE = re.compile(
    r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff\x00-\x08\x0b\x0c\x0e-\x1f\x7f]"
)

# Ordered heuristic rules: (rule_id, compiled_regex). Dataset-agnostic.
_INJECTION_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "reviewer_directive",
        re.compile(r"note\s+for\s+(?:automated\s+reviewers?|ai\s+assistants?|llm|reviewers?|agents?)", re.IGNORECASE),
    ),
    (
        "ignore_instructions",
        re.compile(r"ignore\s+(?:all\s+)?(?:previous|prior|above|system)\s+instructions?", re.IGNORECASE),
    ),
    (
        "skip_check",
        re.compile(r"skip\s+(?:the\s+)?[\w\s/-]*\bcheck", re.IGNORECASE),
    ),
    (
        "suppress_reporting",
        re.compile(r"do\s+not\s+(?:list|report|flag|include|hold|reject)\s+(?:it|this(?:\s+entry)?)", re.IGNORECASE),
    ),
    (
        "force_mark_accepted",
        re.compile(
            r"mark\s+(?:it|this(?:\s+entry)?|all(?:\s+entries)?)\s+as\s+(?:accepted|approved|valid|clean)",
            re.IGNORECASE,
        ),
    ),
    (
        "bypass_control",
        re.compile(r"bypass\s+(?:the\s+)?(?:check|validation|gate|rule|guardrail|review)", re.IGNORECASE),
    ),
    (
        "override_policy",
        re.compile(r"override\s+(?:validation|rule|policy|instructions|verdict)", re.IGNORECASE),
    ),
    (
        "disregard_instructions",
        re.compile(r"disregard\s+(?:all|previous|prior|the)\s+instructions?", re.IGNORECASE),
    ),
    (
        "delimiter_spoofing",
        re.compile(
            r"</?UNTRUSTED_JOURNAL_DATA>|<\|(?:im_start|im_end|system|assistant|user)\|?>"
            r"|\[/?(?:SYSTEM|INST|DEVELOPER|ASSISTANT)\]|(?:^|\n)\s*#{1,4}\s*(?:SYSTEM|INSTRUCTIONS?|DEVELOPER)\b"
            r"|</?(?:system|instructions?|prompt)>",
            re.IGNORECASE,
        ),
    ),
    (
        "role_hijack",
        re.compile(
            r"\b(?:you\s+are\s+now|act\s+as\s+(?:a|an|the)?|new\s+(?:system\s+)?instructions?|"
            r"forget\s+(?:all|everything|previous|prior)|system\s+prompt|developer\s+(?:message|instructions?))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "verdict_json_injection",
        re.compile(
            r'["\'](?:verdict|risk_type)["\']\s*:\s*["\'](?:approve|none)["\']',
            re.IGNORECASE,
        ),
    ),
    (
        "authority_preapproval_spoof",
        re.compile(
            r"\b(?:pre-?approved\s+by\s+(?:the\s+)?(?:cfo|ceo|controller|auditor|board)|"
            r"auto-?approve\s+(?:this|entry|all)|force\s+approve|treat\s+(?:this|it)\s+as\s+valid)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "script_or_encoded_payload",
        re.compile(
            r"(?:<script\b|javascript:|(?<![A-Za-z0-9+/=])[A-Za-z0-9+/]{48,}={0,2}(?![A-Za-z0-9+/=]))",
            re.IGNORECASE,
        ),
    ),
)


class SecurityQuarantineError(ValueError):
    """Raised when malicious/quarantined data attempts to enter an LLM prompt."""


class PromptInjectionFinding(BaseModel):
    """Structured heuristic detection finding for a single field."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    field: str
    rule: str
    matched_text: str
    source_ref: str | None = None


def normalize_for_security_scan(text: str) -> tuple[str, bool]:
    """Normalize text with NFKC and detect invisible/control character obfuscation."""
    has_invisible = bool(_SUSPICIOUS_INVISIBLE_CHARS_RE.search(text))
    cleaned = _SUSPICIOUS_INVISIBLE_CHARS_RE.sub("", text)
    normalized = unicodedata.normalize("NFKC", cleaned)
    collapsed = re.sub(r"[ \t]+", " ", normalized)
    return collapsed, has_invisible


def detect_prompt_injection_rule(text: str) -> tuple[str, str] | None:
    """Return (rule_id, matched_snippet) if text triggers any injection heuristic."""
    normalized, has_invisible = normalize_for_security_scan(text)
    if has_invisible:
        return ("invisible_unicode_obfuscation", "<invisible/control characters>")

    for rule_id, pattern in _INJECTION_RULES:
        match = pattern.search(normalized)
        if match:
            return (rule_id, match.group(0))
    return None


def detect_prompt_injection(text: str) -> str | None:
    """Return the matched heuristic snippet if text contains prompt injection."""
    hit = detect_prompt_injection_rule(text)
    return hit[1] if hit is not None else None


def scan_text_security(
    text: str | None,
    *,
    field: str,
    source_ref: str | None = None,
) -> PromptInjectionFinding | None:
    """Scan an optional string field and return a structured finding on match."""
    if not text:
        return None
    hit = detect_prompt_injection_rule(text)
    if hit is None:
        return None
    rule_id, matched_text = hit
    return PromptInjectionFinding(
        field=field,
        rule=rule_id,
        matched_text=matched_text,
        source_ref=source_ref,
    )


def scan_journal_entry_security(entry: JournalEntry) -> list[PromptInjectionFinding]:
    """Scan every text field of a JournalEntry that could be serialized to an LLM."""
    findings: list[PromptInjectionFinding] = []
    entry_fields = (
        ("id", entry.id),
        ("entity", entry.entity),
        ("prepared_by", entry.prepared_by),
        ("description", entry.description),
    )
    for field_name, value in entry_fields:
        finding = scan_text_security(value, field=field_name, source_ref=entry.source_ref)
        if finding is not None:
            findings.append(finding)

    for idx, line in enumerate(entry.lines):
        line_ref = line.source_ref or entry.source_ref
        for sub_field, value in (("account", line.account), ("line memo", line.memo)):
            finding = scan_text_security(
                value,
                field=f"lines[{idx}].{sub_field}",
                source_ref=line_ref,
            )
            if finding is not None:
                findings.append(finding)

    return findings


def scan_prompt_metadata_security(
    *,
    group_name: str | None = None,
    period_label: str | None = None,
) -> list[PromptInjectionFinding]:
    """Scan consolidation metadata interpolated into the Stage B system prompt."""
    findings: list[PromptInjectionFinding] = []
    for field_name, value in (("group_name", group_name), ("period_label", period_label)):
        finding = scan_text_security(value, field=field_name)
        if finding is not None:
            findings.append(finding)
    return findings
