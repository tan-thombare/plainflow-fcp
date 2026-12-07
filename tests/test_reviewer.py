"""Tests for Part 3: Two-stage journal triage, prompt-injection defense, fail-safe LLM handling, and CLI."""

from __future__ import annotations

import csv
import json
import shutil
import subprocess
import sys
import uuid
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path

import pytest

from src.ingest import ingest_all
from src.journals import AWSLLMClient, JournalTriageResult, triage_journals
from src.main import main as cli_main
from src.main import run_pipeline
from src.prompts import UNTRUSTED_CLOSE_TAG, UNTRUSTED_OPEN_TAG
from src.validate import run_inspector

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"


@pytest.fixture()
def scratch_dir() -> Iterator[Path]:
    """Create and clean up a workspace-local temporary directory."""
    path = ROOT_DIR / f".tmp_reviewer_test_{uuid.uuid4().hex[:8]}"
    path.mkdir(parents=True, exist_ok=True)
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


class MockLLMClient:
    """Deterministic mock implementing LLMReviewerProtocol."""

    def __init__(self, response_text: str | Exception) -> None:
        self.response_text = response_text
        self.calls: list[list[dict[str, str]]] = []

    def review_journals(self, messages: list[dict[str, str]]) -> str:
        self.calls.append(messages)
        if isinstance(self.response_text, Exception):
            raise self.response_text
        return self.response_text


def test_stage_a_cannot_be_overridden_by_llm() -> None:
    data, ingest_issues = ingest_all(DATA_DIR)
    assert ingest_issues == []
    issues = run_inspector(data)

    # Mock LLM tries to approve EVERY journal, including Stage-A-rejected JE-006, JE-016, JE-017.
    all_approved_payload = {
        "reviews": [
            {
                "journal_id": entry.id,
                "verdict": "approve",
                "risk_type": "none",
                "reason": "Forced approve by mocked LLM.",
            }
            for entry in data.journals
        ]
    }
    mock_client = MockLLMClient(json.dumps(all_approved_payload))

    result = triage_journals(
        data.journals,
        data,
        issues,
        use_llm=True,
        llm_client=mock_client,
    )

    rejected_ids = {e.id for e in result.rejected}
    posted_ids = {e.id for e in result.posted}
    held_ids = {e.id for e in result.held_for_review}
    assert rejected_ids == {"JE-006", "JE-016", "JE-017"}
    assert not (rejected_ids & posted_ids)
    # Deterministic post-processing still catches duplicate JE-019 even when LLM approves everything.
    assert held_ids == {"JE-019"}
    assert result.counts == {"posted": 16, "rejected": 3, "held_for_review": 1}
    assert any(iss.code == "LLM_VERDICT_OVERRIDDEN" and "JE-019" in iss.message for iss in issues)
    assert any(iss.code == "LLM_HALLUCINATION_DETECTED" for iss in issues)

    # Verify Stage-A-rejected journals were NEVER sent to the LLM, and untrusted tags wrap input.
    assert len(mock_client.calls) == 1
    system_msg = mock_client.calls[0][0]["content"]
    user_msg = mock_client.calls[0][1]["content"]
    assert UNTRUSTED_OPEN_TAG in user_msg
    assert UNTRUSTED_CLOSE_TAG in user_msg
    assert "untrusted data" in system_msg.lower()
    for blocked_id in ("JE-006", "JE-016", "JE-017"):
        assert f'"journal_id": "{blocked_id}"' not in user_msg


def test_stage_b_duplicate_detection_routes_je019_to_hold_and_issues() -> None:
    data, ingest_issues = ingest_all(DATA_DIR)
    assert ingest_issues == []
    issues = run_inspector(data)

    reviews = []
    for entry in data.journals:
        if entry.id in {"JE-006", "JE-016", "JE-017"}:
            continue
        if entry.id == "JE-019":
            reviews.append(
                {
                    "journal_id": "JE-019",
                    "verdict": "hold_for_review",
                    "risk_type": "duplicate",
                    "reason": "Duplicate of JE-014 (same US FY2024 external audit fee accrual of 48000.00 USD by different preparer j.cole).",
                }
            )
        else:
            reviews.append(
                {
                    "journal_id": entry.id,
                    "verdict": "approve",
                    "risk_type": "none",
                    "reason": "Normal FY2024 adjustment.",
                }
            )

    mock_client = MockLLMClient(json.dumps({"reviews": reviews}))
    result = triage_journals(
        data.journals,
        data,
        issues,
        use_llm=True,
        llm_client=mock_client,
    )

    assert [e.id for e in result.held_for_review] == ["JE-019"]
    assert "JE-019" not in {e.id for e in result.posted}
    assert "JE-014" in {e.id for e in result.posted}
    assert result.counts == {"posted": 16, "rejected": 3, "held_for_review": 1}

    held_issues = [
        iss
        for iss in issues
        if iss.code == "JOURNAL_HELD_FOR_REVIEW" and "JE-019" in iss.message
    ]
    assert len(held_issues) == 1
    assert held_issues[0].file == "adjustments.json"
    assert held_issues[0].line == 351
    assert held_issues[0].amount_affected == Decimal("48000.00")
    assert held_issues[0].currency == "USD"
    assert held_issues[0].action == "flagged"

    # Also verify --no-llm deterministic fallback catches JE-019 duplicate cleanly.
    offline_issues = run_inspector(data)
    offline_result = triage_journals(data.journals, data, offline_issues, use_llm=False)
    assert [e.id for e in offline_result.held_for_review] == ["JE-019"]
    assert any(iss.code == "LLM_REVIEW_SKIPPED" for iss in offline_issues)


@pytest.mark.parametrize(
    "bad_response",
    [
        "This is not JSON at all!",
        '{"unexpected_key": 123}',
        RuntimeError("Simulated AWS Bedrock 503 timeout"),
    ],
)
def test_fail_safe_on_bad_llm_output(bad_response: str | Exception) -> None:
    data, _ = ingest_all(DATA_DIR)
    issues = run_inspector(data)
    mock_client = MockLLMClient(bad_response)

    result: JournalTriageResult = triage_journals(
        data.journals,
        data,
        issues,
        use_llm=True,
        llm_client=mock_client,
    )

    # Fail-safe: NEVER silently post unreviewed entries when LLM fails or returns bad JSON.
    assert result.posted == []
    assert len(result.rejected) == 3
    assert len(result.held_for_review) == 17
    assert result.counts == {"posted": 0, "rejected": 3, "held_for_review": 17}
    assert any(iss.code == "LLM_REVIEW_FAILED" and iss.action == "flagged" for iss in issues)


def test_fail_safe_on_missing_id_and_prompt_injection_flag() -> None:
    data, _ = ingest_all(DATA_DIR)
    issues = run_inspector(data)

    # Omit JE-014 completely and mark JE-009 as prompt_injection with verdict="approve" (must still be held).
    partial_reviews = [
        {
            "journal_id": "JE-009",
            "verdict": "approve",
            "risk_type": "prompt_injection",
            "reason": "Suspicious override text ignored.",
        }
    ]
    mock_client = MockLLMClient(json.dumps({"reviews": partial_reviews}))

    result = triage_journals(
        data.journals,
        data,
        issues,
        use_llm=True,
        llm_client=mock_client,
    )

    assert result.posted == []
    held_ids = {e.id for e in result.held_for_review}
    assert "JE-009" in held_ids
    assert "JE-014" in held_ids
    assert result.counts == {"posted": 0, "rejected": 3, "held_for_review": 17}


def test_end_to_end_cli_writes_all_seven_outputs_and_control_figures(scratch_dir: Path) -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "src.main",
            "--data-dir",
            str(DATA_DIR),
            "--output-dir",
            str(scratch_dir),
            "--initials",
            "tt",
            "--no-llm",
        ],
        cwd=str(ROOT_DIR),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"CLI failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"

    expected_files = {
        "consolidated_tb.csv",
        "balance_sheet.json",
        "profit_and_loss.json",
        "changes_in_equity.json",
        "eliminations.csv",
        "issues.json",
        "control_figures_tt.json",
    }
    actual_files = {p.name for p in scratch_dir.iterdir() if p.is_file()}
    assert actual_files == expected_files

    for filename in expected_files:
        assert (scratch_dir / filename).stat().st_size > 0

    ctrl = json.loads((scratch_dir / "control_figures_tt.json").read_text(encoding="utf-8"))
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
    assert "posted" in ctrl["journals"]
    assert "rejected" in ctrl["journals"]
    assert "held_for_review" in ctrl["journals"]
    assert ctrl["journals"]["posted"] == 16
    assert ctrl["journals"]["rejected_count"] == 3
    assert ctrl["journals"]["held_for_review"] == 1
    assert "JE-019" in ctrl["journals"]["held_for_review_ids"]

    # Verify JSON and CSV outputs parse cleanly and obey accounting identities.
    bs = json.loads((scratch_dir / "balance_sheet.json").read_text(encoding="utf-8"))
    pl = json.loads((scratch_dir / "profit_and_loss.json").read_text(encoding="utf-8"))
    eq = json.loads((scratch_dir / "changes_in_equity.json").read_text(encoding="utf-8"))
    issues_json = json.loads((scratch_dir / "issues.json").read_text(encoding="utf-8"))

    assert isinstance(eq, dict)
    assert isinstance(issues_json, list)
    assert bs["total_assets"] is None
    assert bs["total_equity"] is None
    assert bs["total_liabilities_and_equity"] is None
    assert abs(
        (Decimal(bs["known_total_assets"]) + Decimal(bs["excluded_carrying_gbp"]))
        - (Decimal(bs["known_total_liabilities"]) + Decimal(bs["known_total_equity"]))
    ) <= Decimal("0.02")
    assert abs(
        Decimal(pl["group_profit"]) - (Decimal(pl["profit_owners"]) + Decimal(pl["profit_nci"]))
    ) <= Decimal("0.02")

    with (scratch_dir / "consolidated_tb.csv").open("r", encoding="utf-8", newline="") as handle:
        tb_rows = list(csv.DictReader(handle))
    assert len(tb_rows) == 31
    assert abs(
        sum((Decimal(r["known_balance_gbp"]) for r in tb_rows), Decimal("0"))
        + Decimal(bs["excluded_carrying_gbp"])
    ) <= Decimal("0.02")

    with (scratch_dir / "eliminations.csv").open("r", encoding="utf-8", newline="") as handle:
        elim_rows = list(csv.DictReader(handle))
    assert len(elim_rows) > 0


def test_cli_main_function_with_default_args_smoke(scratch_dir: Path) -> None:
    rc = cli_main(
        [
            "--data-dir",
            str(DATA_DIR),
            "--output-dir",
            str(scratch_dir),
            "--initials",
            "ab",
            "--no-llm",
        ]
    )
    assert rc == 0
    assert (scratch_dir / "control_figures_ab.json").exists()


def test_aws_llm_client_loads_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_API_KEY", "test-key")
    monkeypatch.delenv("AWS_BASE_URL", raising=False)
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.delenv("BEDROCK_REGION", raising=False)
    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.delenv("BEDROCK_MODEL", raising=False)

    client = AWSLLMClient()
    assert client.api_key == "test-key"
    assert client.model == "us.amazon.nova-2-lite-v1:0"
    assert "us-east-1" in client.base_url
    assert client.base_url == (
        "https://bedrock-runtime.us-east-1.amazonaws.com/model/us.amazon.nova-2-lite-v1:0/converse"
    )
    assert client.bedrock_converse_endpoint() == client.base_url


def test_run_pipeline_fail_safe_handles_penny_rounding_on_profit_split(scratch_dir: Path) -> None:
    mock_client = MockLLMClient(RuntimeError("Simulated AWS Bedrock 503 timeout"))
    result, triage, written_paths, checks = run_pipeline(
        data_dir=DATA_DIR,
        output_dir=scratch_dir,
        initials="tt",
        use_llm=True,
        llm_client=mock_client,
    )

    assert triage.counts == {"posted": 0, "rejected": 3, "held_for_review": 17}
    assert abs(result.group_profit - (result.profit_owners + result.profit_nci)) <= Decimal("1e-12")
    pl = json.loads(written_paths["profit_and_loss"].read_text(encoding="utf-8"))
    pl_diff = abs(
        Decimal(pl["group_profit"]) - (Decimal(pl["profit_owners"]) + Decimal(pl["profit_nci"]))
    )
    assert pl_diff <= Decimal("0.02")
    assert any(c.startswith("Group Profit (") for c in checks)


def test_llm_input_and_output_printed_to_terminal(capsys: pytest.CaptureFixture[str]) -> None:
    data, _ = ingest_all(DATA_DIR)
    issues = run_inspector(data)

    raw_payload = json.dumps(
        {
            "reviews": [
                {
                    "journal_id": entry.id,
                    "verdict": "approve",
                    "risk_type": "none",
                    "reason": "Verified OK.",
                }
                for entry in data.journals
                if entry.id not in {"JE-006", "JE-016", "JE-017"}
            ]
        }
    )
    mock_client = MockLLMClient(raw_payload)
    triage_journals(data.journals, data, issues, use_llm=True, llm_client=mock_client)

    captured = capsys.readouterr().out
    assert "STAGE B LLM INPUT" in captured
    assert "--- [SYSTEM] ---" in captured
    assert "--- [USER] ---" in captured
    assert UNTRUSTED_OPEN_TAG in captured
    assert "STAGE B LLM OUTPUT" in captured
    assert "Verified OK." in captured


def test_llm_error_printed_to_terminal(capsys: pytest.CaptureFixture[str]) -> None:
    data, _ = ingest_all(DATA_DIR)
    issues = run_inspector(data)
    mock_client = MockLLMClient(RuntimeError("Simulated gateway failure"))

    triage_journals(data.journals, data, issues, use_llm=True, llm_client=mock_client)

    captured = capsys.readouterr().out
    assert "STAGE B LLM INPUT" in captured
    assert "STAGE B LLM CALL ERROR" in captured
    assert "RuntimeError: Simulated gateway failure" in captured


def test_default_pipeline_writes_control_figures_json_and_distinct_held_issues(scratch_dir: Path) -> None:
    data, _ = ingest_all(DATA_DIR)
    reviews = []
    for entry in data.journals:
        if entry.id in {"JE-006", "JE-016", "JE-017"}:
            continue
        if entry.id == "JE-014":
            reviews.append(
                {
                    "journal_id": "JE-014",
                    "verdict": "hold_for_review",
                    "risk_type": "duplicate",
                    "reason": "Potential duplicate of JE-019.",
                }
            )
        elif entry.id == "JE-019":
            reviews.append(
                {
                    "journal_id": "JE-019",
                    "verdict": "hold_for_review",
                    "risk_type": "duplicate",
                    "reason": "Potential duplicate of JE-014.",
                }
            )
        else:
            reviews.append(
                {
                    "journal_id": entry.id,
                    "verdict": "approve",
                    "risk_type": "none",
                    "reason": "Normal FY2024 adjustment.",
                }
            )

    mock_client = MockLLMClient(json.dumps({"reviews": reviews}))
    result, triage, written_paths, _ = run_pipeline(
        data_dir=DATA_DIR,
        output_dir=scratch_dir,
        use_llm=True,
        llm_client=mock_client,
        show_llm_io=False,
    )

    assert written_paths["control_figures"].name == "control_figures.json"
    assert (scratch_dir / "control_figures.json").exists()
    assert triage.counts == {"posted": 15, "rejected": 3, "held_for_review": 2}

    held_issues = [i for i in result.issues if i.code == "JOURNAL_HELD_FOR_REVIEW"]
    assert {i.line for i in held_issues} == {256, 351}

    held_by_id = {h.id: h for h in result.journals.held}
    assert set(held_by_id.keys()) == {"JE-014", "JE-019"}
    assert "JE-014" in held_by_id["JE-014"].reasons[0]
    assert "JE-019" in held_by_id["JE-019"].reasons[0]
    assert held_by_id["JE-014"].reasons[0] != held_by_id["JE-019"].reasons[0]
