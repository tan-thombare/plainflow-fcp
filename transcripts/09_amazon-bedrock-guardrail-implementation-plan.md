# 09. Amazon Bedrock Guardrail Implementation Plan

- **Conversation ID:** `b5820531-8362-495e-8d7a-9c8714cbea02`
- **Messages & Steps:** 101 recorded steps

---

## User (`2026-12-06T05:21:27Z`)

Make implementation plan to apply amazon bedrock guardrail for our LLM againt prompt injections. 
Make sure if a malicious activity is found in data using heuristics it should not be sent to LLM (even with flagged) and should be marked.
And lastly instead of taking LLM output as is do post processing and check if LLM output is actually correct (check traceability, hellucinations, determinictic code to check LLM output) so that even if a prompt injection is successful LLM cant do any damage.

### Assistant (`2026-12-06T05:21:27Z`)

> *Tools invoked: `update_focus, run_command`*

### Assistant (`2026-12-06T05:21:37Z`)

> *Tools invoked: `read_file, read_file, read_file, read_file, read_file`*

### Assistant (`2026-12-06T05:21:41Z`)

> *Tools invoked: `read_file, read_file, read_file, read_file, read_file`*

### Assistant (`2026-12-06T05:21:45Z`)

> *Tools invoked: `read_file, read_file, read_file`*

### Assistant (`2026-12-06T05:21:49Z`)

> *Tools invoked: `read_file, read_file`*

### Assistant (`2026-12-06T05:21:54Z`)

> *Tools invoked: `update_focus, run_command`*

### Assistant (`2026-12-06T05:22:06Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-06T05:22:15Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-06T05:22:24Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-06T05:22:53Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-06T05:23:04Z`)

> *Tools invoked: `manage_task`*

### Assistant (`2026-12-06T05:23:07Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-06T05:23:14Z`)

> *Tools invoked: `read_file`*

### Assistant (`2026-12-06T05:23:18Z`)

> *Tools invoked: `read_file`*

### Assistant (`2026-12-06T05:23:35Z`)

> *Tools invoked: `update_focus, write_file`*

### Assistant (`2026-12-06T05:24:34Z`)

I have created the implementation plan in [implementation_plan.md](file:///C:/Users/tanma/.gemini/antigravity/brain/b5820531-8362-495e-8d7a-9c8714cbea02/implementation_plan.md), tailored to [src/journals.py](file:///c:/Users/tanma/AI_products/plainflow/src/journals.py), [src/validate.py](file:///c:/Users/tanma/AI_products/plainflow/src/validate.py), [src/prompts.py](file:///c:/Users/tanma/AI_products/plainflow/src/prompts.py), and [src/consolidate.py](file:///c:/Users/tanma/AI_products/plainflow/src/consolidate.py).

Before implementing, please confirm these 3 design choices highlighted in the plan:

1. **Routing of heuristic-quarantined entries (when accounting checks pass, e.g., balanced & in-period, but prompt injection is detected):**
   - Route to `rejected` (`action="blocked"` via `MALICIOUS_DATA_QUARANTINED`, alongside `PROMPT_INJECTION_DETECTED`), **or** route to `held_for_review` (still excluded from the LLM and never posted, awaiting manual review)?
2. **Batch behavior when Amazon Bedrock Guardrail intervenes (`stopReason == "guardrail_intervened"`):**
   - Run per-entry `ApplyGuardrail` (`source="INPUT"`) to isolate only the offending journal entry and re-run `Converse` on the clean entries, **or** fail-safe hold the entire batch immediately?
3. **AWS authentication for Bedrock Guardrails:**
   - Keep Bearer-token `AWS_API_KEY` over `httpx` only, **or** also support IAM/SigV4 via `boto3` (`bedrock` / `bedrock-runtime`)?

---

## User (`2026-12-06T05:29:09Z`)

1. route to rejected
2. Tell me how batching will work here.
3. Use AWS_API_KEY 

Answer 2

### Assistant (`2026-12-06T05:29:09Z`)

Got it — **Decision 1 (`rejected`)** and **Decision 3 (`AWS_API_KEY` via Bearer HTTP)** are locked in. Here is how batching works for **Decision 2**:

### How Batching Works Today
In [`triage_journals`](file:///c:/Users/tanma/AI_products/plainflow/src/journals.py#L659-L670) and [`serialize_journals_untrusted`](file:///c:/Users/tanma/AI_products/plainflow/src/prompts.py#L71-L93), all Stage-A-passing journals (e.g., 17 entries) are serialized into a single JSON array inside `<UNTRUSTED_JOURNAL_DATA>...</UNTRUSTED_JOURNAL_DATA>` and sent in **one** `Converse` API call.

- **Why they must be batched together:** Checks like cross-preparer duplicate detection (`JE-014` vs. `JE-019`) require the LLM to compare entries against each other in the same context.
- **Normal case (clean batch):** With Bedrock Guardrail attached (`guardrailConfig` + `guardContent`), a clean batch still takes **1 `Converse` call** — no extra requests.

---

### What Happens When Bedrock Guardrail Blocks a Batch (`stopReason == "guardrail_intervened"`)
Because Bedrock evaluates the `guardContent` block as a single unit, if **even 1** entry in the batch has a novel prompt injection that bypassed Stage A heuristics, Bedrock blocks the **entire** `Converse` call and returns no reviews.

You have two ways to handle that blocked batch:

1. **Option A — Isolate offending entries with `ApplyGuardrail`, then retry the clean batch (Recommended):**
   - Only when `Converse` returns `guardrail_intervened` on input, call Bedrock's `ApplyGuardrail` endpoint (`POST /guardrail/{id}/version/{ver}/apply` with `AWS_API_KEY` and `source: "INPUT"`) on each entry (or binary-split sub-batches if large).
   - `ApplyGuardrail` runs **only the guardrail classifier** (no LLM inference).
   - Any entry flagged by `ApplyGuardrail` is marked (`GUARDRAIL_PROMPT_ATTACK_BLOCKED`) and routed to `rejected` (never sent to the LLM again).
   - The remaining clean entries are re-batched into one `Converse` call so duplicate detection and semantic review still succeed for the rest of the batch.
   - If `ApplyGuardrail` fails or intervention occurs on `OUTPUT`, it fails safe and holds the batch.

2. **Option B — Fail-safe hold the entire batch immediately:**
   - Do not make any `ApplyGuardrail` isolation calls.
   - If `Converse` returns `guardrail_intervened`, mark all entries in that batch as `held_for_review` (`posted = []`).
   - Simpler, but a single poisoned journal entry blocks every other clean entry in the batch from being reviewed/posted.

Which option (**Option A** or **Option B**) would you like to use for Decision 2, and should I update the plan and start implementing once you confirm?

---

## User (`2026-12-06T05:34:36Z`)

use Option A and start implementing the plan

### Assistant (`2026-12-06T05:34:36Z`)

> *Tools invoked: `update_steps, update_focus, run_command`*

### Assistant (`2026-12-06T05:34:51Z`)

> *Tools invoked: `update_steps, update_focus, write_file`*

### Assistant (`2026-12-06T05:35:29Z`)

> *Tools invoked: `read_file, read_file, read_file`*

### Assistant (`2026-12-06T05:35:35Z`)

> *Tools invoked: `update_steps, update_focus, edit_file, edit_file`*

### Assistant (`2026-12-06T05:35:45Z`)

> *Tools invoked: `update_steps, update_focus, write_file`*

### Assistant (`2026-12-06T05:36:27Z`)

> *Tools invoked: `edit_file`*

### Assistant (`2026-12-06T05:36:35Z`)

> *Tools invoked: `update_steps, update_focus, edit_file`*

### Assistant (`2026-12-06T05:37:03Z`)

> *Tools invoked: `read_file, read_file`*

### Assistant (`2026-12-06T05:37:08Z`)

> *Tools invoked: `edit_file`*

### Assistant (`2026-12-06T05:37:37Z`)

> *Tools invoked: `update_steps, update_focus, edit_file, edit_file, write_file`*

### Assistant (`2026-12-06T05:37:51Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-06T05:38:03Z`)

> *Tools invoked: `edit_file, write_file`*

### Assistant (`2026-12-06T05:38:33Z`)

> *Tools invoked: `update_steps, update_focus, run_command`*

### Assistant (`2026-12-06T05:38:45Z`)

> *Tools invoked: `update_steps, run_command`*

### Assistant (`2026-12-06T05:38:52Z`)

Implemented the three-layer prompt-injection defense, Amazon Bedrock Guardrails integration, and deterministic post-processing verification across the Stage B journal review pipeline:

### 1. Pre-LLM Heuristic Quarantine (`rejected`, Never Sent to LLM)
- **[src/security.py](file:///c:/Users/tanma/AI_products/plainflow/src/security.py)**: Added `normalize_for_security_scan` (NFKC normalization + invisible/bidi control character detection), expanded dataset-agnostic rules (`_INJECTION_RULES`) covering delimiter spoofing, role hijacking, JSON verdict injection, authority pre-approval spoofing, and encoded/script payloads, plus `scan_journal_entry_security` (scanning `id`, `entity`, `prepared_by`, `description`, `account`, and `line.memo`) and `scan_prompt_metadata_security`.
- **[src/validate.py](file:///c:/Users/tanma/AI_products/plainflow/src/validate.py)**: Updated `_detect_prompt_injection` and `_check_journals` to use `scan_journal_entry_security`.
- **[src/journals.py](file:///c:/Users/tanma/AI_products/plainflow/src/journals.py)**: Updated `_run_stage_a_gate` so any heuristic hit or pre-existing `PROMPT_INJECTION_DETECTED` issue (even with `action="flagged"`) emits `MALICIOUS_DATA_QUARANTINED` (`action="blocked"`), routes the entry to `rejected` with `flags=["prompt_injection", "quarantined_pre_llm"]`, and excludes it from `stage_a_passed` so it never reaches the LLM.
- **[src/prompts.py](file:///c:/Users/tanma/AI_products/plainflow/src/prompts.py)**: Added belt-and-suspenders `SecurityQuarantineError` guards in `build_system_prompt` and `serialize_journals_untrusted`.

### 2. Amazon Bedrock Guardrails (`AWS_API_KEY` + Option A Batch Isolation)
- **[src/journals.py](file:///c:/Users/tanma/AI_products/plainflow/src/journals.py)**:
  - Updated `AWSLLMClient` to load `BEDROCK_GUARDRAIL_ID`, `BEDROCK_GUARDRAIL_VERSION`, `BEDROCK_GUARDRAIL_TRACE`, and `BEDROCK_GUARDRAIL_REQUIRED`.
  - Updated `_call_bedrock_converse` to send `guardrailConfig`, scope `<UNTRUSTED_JOURNAL_DATA>...</UNTRUSTED_JOURNAL_DATA>` inside `guardContent` (`qualifiers=["guard_content"]`), and raise `GuardrailIntervenedError` when `stopReason == "guardrail_intervened"`.
  - Added `apply_guardrail` (`/guardrail/{id}/version/{ver}/apply` with Bearer `AWS_API_KEY`) and `_isolate_guardrail_entries` (Option A): on input intervention, isolates poisoned entries into `rejected` (`GUARDRAIL_PROMPT_ATTACK_BLOCKED`) and retries the remaining clean batch; on output intervention or isolation failure, fails safe and holds the batch. Also enforces pre/post `apply_guardrail` checks on `_call_openai_compatible`.
- **[src/consolidate.py](file:///c:/Users/tanma/AI_products/plainflow/src/consolidate.py)**: Updated `_summarize_journals` to recognize `GUARDRAIL_PROMPT_ATTACK_BLOCKED` in batch hold summaries.
- **[.env.example](file:///c:/Users/tanma/AI_products/plainflow/.env.example)** & **[scripts/setup_bedrock_guardrail.py](file:///c:/Users/tanma/AI_products/plainflow/scripts/setup_bedrock_guardrail.py)**: Documented guardrail env vars and added a provisioning script creating a Bedrock Guardrail with `PROMPT_ATTACK` (`inputStrength="HIGH"`, `outputStrength="NONE"`, `inputAction="BLOCK"`).

### 3. Deterministic LLM Output Post-Processing & Verification
- **[src/review_verifier.py](file:///c:/Users/tanma/AI_products/plainflow/src/review_verifier.py)**: Added `verify_and_postprocess_reviews` to run before any entry is posted:
  - **Response integrity:** Rejects duplicate `journal_id` verdicts (`LLM_OUTPUT_ANOMALY`), logs hallucinated/out-of-batch `journal_id`s (`LLM_HALLUCINATION_DETECTED`), and overrides any `verdict="approve"` paired with non-`none` `risk_type` or contradictory rationale.
  - **Traceability & anti-hallucination:** Dynamically validates cited journal IDs, monetary amounts, and account codes against `IngestedData`, holding entries on fabricated citations (`LLM_HALLUCINATION_DETECTED`), and populates `source_ref` / `related_source_refs` / `verification_status` on `JournalDecision`.
  - **Zero-trust deterministic shadow checks:** Re-verifies Stage A + security invariants, detects exact/near duplicates across preparers even if a compromised LLM approved them (`LLM_VERDICT_OVERRIDDEN`), catches out-of-period year references without deferral rationale and unsupported reversals, and verifies read-only immutability of every posted `JournalEntry`.

### Verification
- Ran `uv run pytest -v`: **37 passed in 1.86s** across [tests/test_calculator.py](file:///c:/Users/tanma/AI_products/plainflow/tests/test_calculator.py), [tests/test_inspector.py](file:///c:/Users/tanma/AI_products/plainflow/tests/test_inspector.py), [tests/test_no_hardcoded_data.py](file:///c:/Users/tanma/AI_products/plainflow/tests/test_no_hardcoded_data.py), [tests/test_reviewer.py](file:///c:/Users/tanma/AI_products/plainflow/tests/test_reviewer.py) (updated `test_stage_a_cannot_be_overridden_by_llm` because deterministic post-processing now catches duplicate `JE-019` even when the mock LLM approves all entries), and [tests/test_security_and_verification.py](file:///c:/Users/tanma/AI_products/plainflow/tests/test_security_and_verification.py) (Bedrock HTTP calls mocked via `httpx.Client.post` monkeypatch).

### Next Step to Activate Live Bedrock Guardrail
Run `uv run python scripts/setup_bedrock_guardrail.py` (with `AWS_API_KEY` set in `.env`) to create and publish the guardrail, then set `BEDROCK_GUARDRAIL_ID`, `BEDROCK_GUARDRAIL_VERSION`, and optionally `BEDROCK_GUARDRAIL_REQUIRED=true` in `.env`.

---

## Artifact: [09_artifact_implementation_plan.md](./09_artifact_implementation_plan.md)
