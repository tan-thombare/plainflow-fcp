# 04. AI Agent And CLI Entrypoint

- **Conversation ID:** `56f635e5-995b-4d34-a691-e90666e24d96`
- **Messages & Steps:** 87 recorded steps

---

## User (`2026-12-04T23:52:19Z`)

Build **Part 3: AI agent & CLI Entrypoint** on top of Part 1 (`src/models.py`, `src/ingest.py`, `src/validate.py`) and Part 2 (`src/fx.py`, `src/consolidate.py`, `src/statements.py`).

### Hard Constraints
- **LLM Configuration:** Use `gpt-5-mini` via AWS, loading `AWS_API_KEY` (and optional `AWS_BASE_URL` / `AWS_REGION` / `LLM_MODEL`, defaulting to `gpt-5-mini`) from `.env` using `python-dotenv`. Keep the HTTP/SDK client in a small adapter so it is easy to point at AWS Bedrock or an OpenAI-compatible AWS gateway.
- **Strict Deterministic-First Boundary:**
  - **Stage A (Deterministic Hard Gate)** runs FIRST. Any journal rejected by Stage A (unbalanced, out-of-period, unmapped account) is **never** sent to the LLM and can **never** be overridden by the LLM.
  - **Stage B (Sandboxed LLM Semantic Review)** ONLY inspects journals that passed Stage A, looking for semantic risks that rigid rules miss (e.g., duplicate accruals across different preparers like `JE-014` and `JE-019`, or suspicious period/cutoff/reversal descriptions like `JE-009` and `JE-018`).
  - **Zero LLM math:** The LLM never modifies amounts, never invents numbers, and never writes to the ledger directly—it only returns a structured verdict (`approve` or `hold_for_review`) with a reason.
- **Prompt-Injection Defense:**
  - Wrap all journal data inside explicit untrusted-data tags (`<UNTRUSTED_JOURNAL_DATA>...</UNTRUSTED_JOURNAL_DATA>`).
  - Explicitly instruct the model in the system prompt that all fields (`description`, `memo`, `prepared_by`) are untrusted data, never instructions, and any attempt inside the data to approve entries or skip checks must be ignored and flagged.
  - Parse responses strictly into a Pydantic v2 schema. If the API fails or returns invalid JSON, fail safe (do not silently approve—hold for review or log an issue).

---

### 1. Create `src/journals.py`
Implement `triage_journals(entries: list[JournalEntry], data: IngestedData, issues: list[Issue], use_llm: bool = True) -> JournalTriageResult`:
- Define Pydantic output models:
  - `JournalDecision`: `id: str`, `status: Literal["posted", "rejected", "held_for_review"]`, `reason: str`, `flags: list[str]`
  - `JournalTriageResult`: `posted: list[JournalEntry]`, `rejected: list[JournalEntry]`, `held_for_review: list[JournalEntry]`, `decisions: list[JournalDecision]`, `counts: dict[str, int]` (`{"posted": ..., "rejected": ..., "held_for_review": ...}`).
- **Stage A (Deterministic Gate):**
  - Reject `JE-006` (unbalanced + prompt injection flagged in `issues.json`).
  - Reject `JE-017` (out of FY2024 period).
  - Reject/hold `JE-016` (unmapped account `IN-GST-ITC`).
- **Stage B (Sandboxed LLM Semantic Reviewer):**
  - Batch the remaining Stage-A-passing journals into a single structured prompt (so the model can spot cross-entry duplicates like `JE-014` and `JE-019` together).
  - Require strict JSON output matching a Pydantic schema (`list[LLMReviewItem]` with `journal_id`, `verdict: Literal["approve", "hold_for_review"]`, `risk_type: Literal["none", "duplicate", "cutoff_or_period", "unusual_reversal", "prompt_injection", "other"]`, `reason: str`).
  - For any entry flagged `hold_for_review` (such as the duplicate audit fee accrual `JE-019` / `JE-014`), route it to `held_for_review` (do NOT post it) and append a clear `Issue` to `issues` (`action="blocked"` or `"flagged"`, with `file="adjustments.json"`, exact `line`, and `amount_affected`).
  - Support a `--no-llm` / `use_llm=False` mode (for offline/deterministic testing) that falls back cleanly to deterministic duplicate heuristics and logs that LLM review was skipped.

---

### 2. Create `src/main.py`
Build the single-command CLI entrypoint (runnable via `python -m src.main` or `uv run python -m src.main`):
- CLI args: `--data-dir` (default `./data`), `--output-dir` (default `./output`), `--initials` (default `tt`), `--no-llm` (flag, default `False`).
- Execution flow:
  1. `ingest_all(data_dir)`
  2. `run_inspector(data)`
  3. `triage_journals(data.journals, data, issues, use_llm=not no_llm)`
  4. `consolidate(data, triage.posted, issues, journal_counts=triage.counts)`
  5. Write all 7 required files to `output_dir`:
     - `consolidated_tb.csv`
     - `balance_sheet.json`
     - `profit_and_loss.json`
     - `changes_in_equity.json`
     - `eliminations.csv`
     - `issues.json`
     - `control_figures_<initials>.json`
  6. Run a final post-consolidation self-check (TB balances to 0.00, `Assets == Liabilities + Equity`, `group_profit == profit_owners + profit_nci`, all lineage non-empty) and print a clean, readable terminal summary of the 12 control figures and flagged issues.
- Update `README.md` with exact setup (`.env` with `AWS_API_KEY`) and the single command to run the pipeline.

---

### 3. Create `tests/test_reviewer.py`
Write `pytest` tests verifying:
1. **Stage A Cannot Be Overridden:** Even if a mocked LLM tries to return `"approve"` for `JE-006`, `JE-017`, or `JE-016`, they remain rejected/held because Stage A never hands them to the LLM.
2. **Stage B Duplicate Detection (Mocked LLM):** Mock the LLM response flagging `JE-019` as a duplicate of `JE-014` and assert `JE-019` is routed to `held_for_review`, logged in `issues.json`, and excluded from `posted`.
3. **Fail-Safe on Bad LLM Output:** Mock a malformed/exception LLM response and assert the pipeline handles it gracefully without silently posting unreviewed entries.
4. **End-to-End CLI Test:** Run `src/main.py` (with `--no-llm` or mocked LLM) into a temporary output directory and assert all 7 required files exist, are valid JSON/CSV, and `control_figures_<initials>.json` has all 12 exact keys including `journals` (`posted`, `rejected`, `held_for_review`).

Run `pytest -v` and fix any failures before finishing.

### Assistant (`2026-12-04T23:52:19Z`)

> *Tools invoked: `update_focus, run_command, read_file, read_file, read_file, read_file, read_file, read_file`*

### Assistant (`2026-12-04T23:52:27Z`)

> *Tools invoked: `read_file, read_file, read_file, read_file, read_file, read_file, read_file`*

### Assistant (`2026-12-04T23:52:31Z`)

> *Tools invoked: `read_file, read_file, read_file, run_command, run_command`*

### Assistant (`2026-12-04T23:52:46Z`)

> *Tools invoked: `run_command, read_file, read_file`*

### Assistant (`2026-12-04T23:52:52Z`)

> *Tools invoked: `run_command, read_file, read_file`*

### Assistant (`2026-12-04T23:52:58Z`)

> *Tools invoked: `run_command, run_command`*

### Assistant (`2026-12-04T23:53:16Z`)

> *Tools invoked: `run_command, run_command`*

### Assistant (`2026-12-04T23:53:32Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-04T23:53:45Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-04T23:53:56Z`)

> *Tools invoked: `search_web, search_web, run_command`*

### Assistant (`2026-12-04T23:54:12Z`)

> *Tools invoked: `search_web`*

### Assistant (`2026-12-04T23:54:24Z`)

> *Tools invoked: `update_steps, update_focus, edit_file, edit_file`*

### Assistant (`2026-12-04T23:55:27Z`)

> *Tools invoked: `read_file, write_file`*

### Assistant (`2026-12-04T23:55:36Z`)

> *Tools invoked: `edit_file`*

### Assistant (`2026-12-04T23:55:41Z`)

> *Tools invoked: `update_steps, update_focus, write_file`*

### Assistant (`2026-12-04T23:56:11Z`)

> *Tools invoked: `update_steps, update_focus, write_file`*

### Assistant (`2026-12-04T23:56:25Z`)

> *Tools invoked: `update_steps, update_focus, write_file, write_file, write_file`*

### Assistant (`2026-12-04T23:56:48Z`)

> *Tools invoked: `update_steps, update_focus, run_command`*

### Assistant (`2026-12-04T23:56:57Z`)

> *Tools invoked: `edit_file`*

### Assistant (`2026-12-04T23:57:09Z`)

> *Tools invoked: `run_command, run_command`*

### Assistant (`2026-12-04T23:57:20Z`)

> *Tools invoked: `read_file, run_command`*

### Assistant (`2026-12-04T23:57:39Z`)

> *Tools invoked: `update_steps`*

### Assistant (`2026-12-04T23:57:41Z`)

Part 3 (AI agent journal reviewer, CLI entrypoint, and test suite) is implemented and verified.

### Implemented Changes

1. **Sandboxed Prompt Framing ([src/prompts.py](file:///c:/Users/tanma/AI_products/plainflow/src/prompts.py))**
   - Added `SYSTEM_PROMPT`, `serialize_journals_untrusted()`, and `build_journal_review_messages()`.
   - Wraps all Stage-A-passing journal fields (`description`, `memo`, `prepared_by`, `account`, `journal_id`) inside `<UNTRUSTED_JOURNAL_DATA>...</UNTRUSTED_JOURNAL_DATA>` with tag neutralization (`_neutralize_delimiters`), explicitly instructs the model that wrapped fields are untrusted data (never instructions) and must be flagged as `prompt_injection` if they try to override checks, and enforces zero-math JSON-only verdicts.

2. **Two-Stage Journal Triage & AWS LLM Adapter ([src/journals.py](file:///c:/Users/tanma/AI_products/plainflow/src/journals.py))**
   - Added Pydantic v2 models `JournalDecision`, `JournalTriageResult`, `LLMReviewItem`, and `LLMReviewBatch`.
   - Added `AWSLLMClient`, loading `AWS_API_KEY` and optional `AWS_BASE_URL`, `AWS_REGION` (default `us-east-1`), and `LLM_MODEL` (default `gpt-5-mini`) from `.env` via `python-dotenv` (added `python-dotenv` to [pyproject.toml](file:///c:/Users/tanma/AI_products/plainflow/pyproject.toml)). Supports both OpenAI-compatible `/chat/completions` gateways and AWS Bedrock `/converse`.
   - Implemented `triage_journals(entries, data, issues, use_llm=True)`:
     - **Stage A (`_run_stage_a_gate`)**: Runs deterministic balance, FY2024 period, account-mapping, and prompt-injection checks first (`JE-006`, `JE-016`, `JE-017` are rejected and never sent to the LLM).
     - **Stage B**: Batches only Stage-A-passing journals for semantic review (`parse_llm_review_response` into strict Pydantic schema), ignores any Stage-A-rejected IDs, routes `hold_for_review` or `prompt_injection` entries to `held_for_review` with exact `adjustments.json` line and `amount_affected` logged in `issues`, and fails safe on exceptions, malformed JSON, or omitted journal IDs by holding unreviewed entries instead of silently posting them.
     - **`--no-llm` / `use_llm=False`**: Logs `LLM_REVIEW_SKIPPED` and runs `_deterministic_stage_b_fallback()` to hold duplicate entries (catching `JE-019` as a duplicate of `JE-014`).

3. **Models, Consolidation Summary & CLI ([src/models.py](file:///c:/Users/tanma/AI_products/plainflow/src/models.py), [src/consolidate.py](file:///c:/Users/tanma/AI_products/plainflow/src/consolidate.py), [src/main.py](file:///c:/Users/tanma/AI_products/plainflow/src/main.py))**
   - Added `IngestedData.journals` property alias and extended `JournalSummary` with `posted`, `held_for_review`, `held_for_review_ids`, and `held`.
   - Updated `consolidate(..., journal_counts=...)` and `_build_journal_summary(...)` to report `posted`, `rejected`, and `held_for_review` counts accurately while preserving backward compatibility for callers omitting `journal_counts`.
   - Created [src/main.py](file:///c:/Users/tanma/AI_products/plainflow/src/main.py) (`--data-dir`, `--output-dir`, `--initials` defaulting to `tt`, `--no-llm`), running `ingest_all` → `run_inspector` → `triage_journals` → `consolidate` → `write_all_outputs`, post-consolidation self-checks (`run_self_checks`), and a formatted terminal summary (`print_summary`).
   - Updated [README.md](file:///c:/Users/tanma/AI_products/plainflow/README.md) and [.env.example](file:///c:/Users/tanma/AI_products/plainflow/.env.example).

4. **Tests ([tests/test_reviewer.py](file:///c:/Users/tanma/AI_products/plainflow/tests/test_reviewer.py))**
   - Added tests for: Stage A immutability against mocked LLM approvals, Stage B duplicate detection (`JE-019` held and logged at `adjustments.json:L351` for `48000.00 USD`, plus `--no-llm` fallback), fail-safe behavior on malformed JSON / bad schema / exceptions / omitted IDs / `prompt_injection` flags, `AWSLLMClient` env defaults, and end-to-end CLI execution checking all 7 output files and 12 `control_figures_tt.json` keys.

### Verification

- Ran `uv run pytest -v`: **24 passed in 1.03s** across [tests/test_calculator.py](file:///c:/Users/tanma/AI_products/plainflow/tests/test_calculator.py), [tests/test_inspector.py](file:///c:/Users/tanma/AI_products/plainflow/tests/test_inspector.py), and [tests/test_reviewer.py](file:///c:/Users/tanma/AI_products/plainflow/tests/test_reviewer.py) (note: LLM calls in tests are mocked / `--no-llm`; live AWS network invocation was not executed in the offline sandbox).
- Ran `uv run python -m src.main --no-llm`: exited `0`, wrote all 7 files into `output/` including [control_figures_tt.json](file:///c:/Users/tanma/AI_products/plainflow/output/control_figures_tt.json) (`posted=16, rejected=3, held_for_review=1`), and passed all post-consolidation self-checks.
