# Design Decisions

Before writing any code, I spent time understanding the financial domain, the trial balances, and the consolidation policies across the three entities (US, UK, India). I structured the project in three incremental parts—**1. Ingestion & Validation (Deterministic)**, **2. Consolidation Calculator (Deterministic)**, and **3. Sandboxed AI Reviewer (LLM)**—and maintained a `tests/` suite from Part 1 onward so defects were caught at the base rather than after the whole pipeline was assembled.

Below are the 7 most important design decisions across the project, drawn from our development sessions ([transcripts/README.md](./transcripts/README.md)).

---

## 1. Deterministic-First 3-Part Architecture (`Ingest/Validate -> Consolidate -> AI Reviewer`)

- **Options considered:**
  1. **End-to-end LLM pipeline:** Have an LLM read the CSVs/JSON, translate FX, compute eliminations/goodwill, and generate the statements.
  2. **Three-part deterministic-first architecture:** Keep ingestion, validation, FX, eliminations, acquisition accounting, and statement generation 100% deterministic (`src/ingest.py`, `src/validate.py`, `src/fx.py`, `src/consolidate.py`, `src/statements.py`), and restrict the LLM strictly to Stage B semantic journal review (`src/journals.py`, `src/prompts.py`) with zero math and zero ledger write access, paired with early `pytest` suites per stage.
  3. **Purely deterministic pipeline (no LLM):** Use only rigid rules and exact keyword checks for manual journals.
- **What I chose:** Option 2 — the three-part deterministic-first split with `tests/` built alongside each part from Day 1.
- **Trade-off:** Higher upfront modularization (explicit Pydantic v2 boundaries between parts and a two-stage journal gate) compared to a single script or pure-LLM flow, in exchange for exact reproducibility, `file:L<line>` provenance on every figure, and zero risk of LLM arithmetic hallucinations.
- **What my AI tool suggested & whether I took it:** Across Conversations 02–04 and 09, the AI tool reinforced the deterministic-first split and later suggested adding a deterministic post-LLM verification layer (`src/review_verifier.py`) so the LLM never acts as an unchecked final authority. **I took this suggestion** (see Decision 5).

---

## 2. Stdlib `csv.DictReader` + `Decimal`-Only Arithmetic Over `pandas` / `float`

- **Options considered:**
  1. **`pandas` / `polars` DataFrames with `float`:** Fast tabular manipulation, but loses physical CSV line numbers during ingestion and introduces binary floating-point rounding drift.
  2. **Stdlib `csv.DictReader` + `Decimal` everywhere:** Parse CSVs via `csv.DictReader` (recording `reader.line_num` for `file:L<line>` provenance) and JSON via `json.loads(..., parse_float=Decimal)`, enforce `StrictDecimal` (`BeforeValidator(_reject_float)`) in `src/models.py`, and round (`ROUND_HALF_UP` to 2 decimal places) **only** at final CSV/JSON serialization.
- **What I chose:** Option 2 (`csv.DictReader` + `Decimal`-only arithmetic + `StrictDecimal`).
- **Trade-off:** More verbose schema-agnostic CSV parsing (`_make_tb_parser` in `src/ingest.py`) and no DataFrame convenience, plus up to `0.02` GBP rounding differences between unrounded totals and independently rounded statement lines (`run_self_checks` in `src/main.py`). In return, every output figure carries exact `file:L<line>` lineage and zero floating-point drift.
- **What my AI tool suggested & whether I took it:** The AI tool suggested enforcing `StrictDecimal` with a Pydantic `BeforeValidator` that raises `TypeError` on `float` inputs (mirrored in `FXResolver.to_gbp`), and later (Conversation 05) suggested allowing a `<= 0.02` GBP rounding tolerance on the serialized P&L split check while keeping unrounded checks at `<= 1e-12` / `<= 1e-18`. **I took both suggestions.**

---

## 3. Missing Closing FX Rate for UK SGD Bank Balance (`sgd_bank_gbp`) — Dual-Field Reporting

- **Options considered:**
  1. **Retain carrying value in totals while nulling only `sgd_bank_gbp.value`:** Keep the historical `23,010.00` GBP carrying amount (`40,000.00` SGD) inside `1100` Cash and `total_assets` (`FX_CARRYING_AMOUNT_RETAINED`, `action="assumed"`).
  2. **Rate-type fallback:** Retranslate using the `opening` (`1.6830`) or `average` (`1.7120`) `GBP/SGD` rate.
  3. **Dual-Field Reporting (`null` affected totals + `known_*` + `excluded_carrying_gbp`):** Exclude `23,010.00` GBP from `1100`, set `sgd_bank_gbp.value` and affected TB/statement totals (`1100` `balance_gbp`, `total_assets`, `total_equity`, `total_liabilities_and_equity`, `3200_retained_earnings`, `translation_reserve_movement`) to `null`, while exposing `known_balance_gbp` (`7,787,215.90` for `1100`), `known_total_assets` (`28,552,262.95`), `known_total_equity` (`18,446,143.15`), and `excluded_carrying_gbp` (`23,010.00`).
  4. **Strict `null` propagation without `known_*` fields, or Fail-Closed:** Emit no numeric cash/asset/equity values at all, or halt all financial statement outputs on `MISSING_FX_RATE`.
- **What I chose:** Option 3 (Dual-Field Reporting), rejecting Option 1 (because unknown values must be `null`, not assumed) and Option 2 (which violates Policy 3 in `data/group_policies.md`).
- **Trade-off:** Adds nullable fields alongside `known_*` fields and requires custom dual-field reconciliation assertions (`known_assets + excluded_carrying_gbp == known_liabilities + known_equity`) across output schemas and tests, instead of single-number totals. In return, no un-retranslated balance is ever presented as authoritative while the remaining 99.9% of the consolidation stays auditable.
- **What my AI tool suggested & whether I took it:** In Conversation 03, the AI tool initially implemented Option 1 (retaining `23,010.00` GBP in reported totals). When I flagged that unknown values must be `null` and not assumed in Conversation 11, the AI proposed four options and recommended Dual-Field Reporting if partial statements are required (or Fail-Closed if incomplete statements should be blocked). **I chose Dual-Field Reporting (Option 1 in that session) and took the recommendation.**

---

## 4. Source-Data-Agnostic Consolidation Instead of Hardcoded Dataset Constants

- **Options considered:**
  1. **Keep dataset-specific constants in code:** Hardcode `US`/`UK`/`IN`, `GBP`, `FY2024`, `DEFAULT_INDIA_CONSIDERATION_INR`, `("UK", "2310"): "2300"`, and dataset journal examples (`JE-014`/`JE-019`) in `SYSTEM_PROMPT`.
  2. **Dynamic resolution from ingested inputs:** Derive group metadata, period dates, presentation currency, TB column layouts, mapping overrides, acquisition terms, and CoA roles dynamically from `entities.csv`, `group_coa.csv`, `acquisition_note.md`, `group_policies.md`, and `adjustments.json`.
- **What I chose:** Option 2, verified by a synthetic multi-currency test suite (`tests/test_no_hardcoded_data.py` using `Acme Holdings`, `FY2026`, `EUR`/`CHF`/`JPY`/`NOK`).
- **Trade-off:** More complex ingestion and dynamic role-matching logic (`_make_tb_parser`, `_parse_acquisition_note`, `_derive_mapping_overrides`, `_CoARoles`), which assumes input files follow structural conventions, versus trivial hardcoded lookups. In return, the pipeline generalizes cleanly to other entities, currencies, and periods without code edits.
- **What my AI tool suggested & whether I took it:** Earlier (Conversations 02–04), the AI tool had embedded several Northwind-specific constants and prompt examples. When I directed it in Conversation 06 to remove all hardcoded source-data values, it designed `resolve_consolidation_context(data)`, dynamic CoA/TB resolution, parameterized `build_system_prompt()`, and the synthetic `Acme Holdings` test. **I took this refactoring.**

---

## 5. Three-Layer Prompt-Injection Defense: Pre-LLM Quarantine + Bedrock Guardrails (Option A) + Post-LLM Verification

- **Options considered:**
  1. **Regex flagging + static `<UNTRUSTED_JOURNAL_DATA>` delimiter only:** Early approach in Parts 1 & 3, which was fragile—structurally valid entries flagged for injection could still reach the LLM, and LLM `"approve"` verdicts were trusted without verification.
  2. **Dual-LLM (CaMeL-style) per-entry extractor + local ML classifier (DeBERTa/Prompt Guard):** Strong architectural isolation, but requires running/maintaining a local transformer classifier or multi-pass extractor LLM calls.
  3. **Three-layer defense on the AWS Bedrock stack:**
     - *Layer 1 (`src/security.py`, `src/journals.py`):* Unicode NFKC + invisible/bidi character normalization and heuristic scanning; any hit (`MALICIOUS_DATA_QUARANTINED`) routes straight to `rejected` and **never** reaches the LLM.
     - *Layer 2 (`src/journals.py`, `scripts/setup_bedrock_guardrail.py`):* Amazon Bedrock Guardrails (`PROMPT_ATTACK=HIGH`) attached via `guardrailConfig`, with **Option A (`ApplyGuardrail` per-entry isolation)** when `guardrail_intervened` triggers so one poisoned entry is quarantined without discarding clean entries in the batch.
     - *Layer 3 (`src/review_verifier.py`):* Deterministic post-processing verifying cited IDs/amounts/accounts against `IngestedData`, enforcing Stage A/security invariants, checking immutability of posted journals, and running deterministic duplicate/cutoff shadow vetoes (`LLM_VERDICT_OVERRIDDEN`).
- **What I chose:** Option 3, routing pre-LLM heuristic hits to `rejected` and using Option A (`ApplyGuardrail` isolation) for batch guardrail interventions.
- **Trade-off:** Keeping clean entries in a single batch preserves cross-entry duplicate detection (`JE-014` vs `JE-019`) in one `Converse` call, at the cost of extra `ApplyGuardrail` HTTP calls when an attack bypasses Stage A heuristics, and maintaining deterministic shadow checks in `src/review_verifier.py` rather than deploying a local ML injection classifier.
- **What my AI tool suggested & whether I took it:** In Conversation 07, the AI tool diagnosed the early regex gaps and suggested Dual-LLM extraction, local classifiers, randomized delimiters, and deterministic post-LLM vetoes. In Conversation 09, it recommended Option A (`ApplyGuardrail` isolation) over holding the whole batch, and asked for my choice on routing (`rejected` vs `held_for_review`) and auth (`AWS_API_KEY` vs `boto3` SigV4). **I chose `rejected` and `AWS_API_KEY`, and took Option A + deterministic post-processing.**

---

## 6. Bedrock Runtime Converse (`us.amazon.nova-2-lite-v1:0`) via `AWS_API_KEY` + Terminal I/O Visibility

- **Options considered:**
  1. **Bedrock Mantle OpenAI-compatible gateway with `gpt-5-mini`:** Initially configured in Part 3, but failed live AWS probes (`404` on Mantle; `400 invalid model identifier` on Bedrock Runtime).
  2. **Bedrock Runtime Converse (`/model/{model}/converse`) with `AWS_API_KEY` Bearer HTTP and `us.amazon.nova-2-lite-v1:0`:** Lightweight `httpx` adapter using `AWS_API_KEY`, printing exact Stage B LLM input, raw output, and errors to the terminal (`show_llm_io=True`).
  3. **`boto3` IAM/SigV4 client:** Standard AWS SDK authentication, requiring IAM credentials/profiles rather than a single `AWS_API_KEY`.
- **What I chose:** Option 2 (`bedrock_converse_endpoint()` with `AWS_API_KEY` Bearer auth, default `us.amazon.nova-2-lite-v1:0`, and terminal I/O logging).
- **Trade-off:** Bearer `AWS_API_KEY` over `httpx` keeps `.env` setup simple, at the cost of not supporting IAM SigV4 without extending `AWSLLMClient`; `nova-2-lite` is fast (`~712 ms` on probe) and cheap, though weaker against prompt injection than frontier models (compensated by Decision 5). Full terminal logging improves auditability at the cost of more verbose CLI output.
- **What my AI tool suggested & whether I took it:** In Conversation 04, the AI tool initially chose `gpt-5-mini` on Bedrock Mantle. When I provided `bedrock_converse_endpoint()` in Conversation 05, it probed available Bedrock models (`us.amazon.nova-2-lite-v1:0`, `openai.gpt-oss-120b-1:0`, `us.anthropic.claude-haiku-4-5-20251001-v1:0`, `us.openai.gpt-5.4`) and suggested `us.amazon.nova-2-lite-v1:0`. **I took `us.amazon.nova-2-lite-v1:0` with `AWS_API_KEY`, and declined adding `boto3` SigV4 in Conversation 09.**

---

## 7. Conservative Treatment of UK `2310` Mapping Mismatch and Duplicate Accruals (`JE-014` & `JE-019`)

- **Options considered:**
  1. **Follow `map_uk.csv` blindly (`2310 -> 4100`) / hold only `JE-019`:** Leaves £180k of UK Deferred Income misclassified as Revenue, and assumes `JE-014` is automatically the valid accrual over `JE-019`.
  2. **Auto-override `2310 -> 2300` with `action="assumed"` logging + hold *both* `JE-014` and `JE-019`:** Dynamically remap `2310` (*Deferred income*) to `2300` (*BS/Liability*) while logging `MAPPING_OVERRIDE`, and route both cross-preparer duplicate accruals (`JE-014` by `r.mehta`, `JE-019` by `j.cole`, `$48,000` each) to `held_for_review` with distinct `issues.json` entries.
- **What I chose:** Option 2 (`15` posted, `3` rejected, `2` held for review).
- **Trade-off:** Remapping `2310 -> 2300` prevents a £180k revenue overstatement and keeps UK's balance sheet intact, at the cost of making an automated assumption (explicitly flagged in `issues.json`). Holding both `JE-014` and `JE-019` reduces `group_profit` by one `$48,000` accrual until a human confirms which entry is valid, rather than guessing between two preparers.
- **What my AI tool suggested & whether I took it:** The AI tool proposed the dynamic CoA-based `MAPPING_OVERRIDE` and, in Conversation 10, fixed issue attribution so both `JE-014` (`adjustments.json:L256`) and `JE-019` (`adjustments.json:L351`) receive separate `JOURNAL_HELD_FOR_REVIEW` entries. **I took both.**
