# Validation & Verification

This document explains how we verified that the Northwind Group FY2024 consolidation outputs in [output/](./output) are accurate, and lists the deterministic checks and independent recomputations performed.

> **Verification Scope Note:** Running `uv run pytest -v` passes all **38 tests** (in `2.20s`), with Stage B LLM / Bedrock HTTP calls mocked or executed offline (`use_llm=False` / `monkeypatch`). Live AWS Bedrock Converse calls (`us.amazon.nova-2-lite-v1:0`) were tested in Conversations 05 and 10, and the artifacts currently in `output/` reflect those live Stage B verdicts (`posted=15`, `rejected=3`, `held_for_review=2`) plus the deterministic Dual-Field FX update from Conversation 11.

---

## 1. Automated Checks Coded in the Pipeline

### A. Ingestion & Type Enforcement (`src/models.py`, `src/ingest.py`)
- **`StrictDecimal` (`_reject_float`):** Rejects any Python `float` at model validation and inside `FXResolver.to_gbp` / `to_presentation_with_sources` (`src/fx.py`), enforcing `Decimal` precision everywhere.
- **Line-level provenance:** `csv.DictReader` (`reader.line_num`) and `json.loads(..., parse_float=Decimal)` attach `file:L<line>` `source_ref` to every ledger row, mapping, FX rate, subledger control, intercompany record, and manual journal. Malformed rows emit `MALFORMED_ROW` issues instead of crashing.

### B. Inspector Deterministic Controls (`src/validate.py::run_inspector`)
All 7 deterministic checks run before consolidation or any LLM call:
1. **`_check_trial_balance_totals`:** Verifies raw trial balances for US, UK, and India each sum to `0.00` in functional currency.
2. **`_check_account_mappings`:** Validates every local code against `map_<entity>.csv` and `group_coa.csv`; catches missing mappings (`JE-016` `IN-GST-ITC` -> `MISSING_MAPPING`), detects BS/PL semantic conflicts (`UK 2310` *Deferred income* mapped to `4100` *Revenue* -> `MAPPING_TYPE_MISMATCH`), and records leading-zero normalizations (`0030` -> `30`).
3. **`_check_subledger_controls`:** Reconciles AR/AP control totals against mapped TB balances; catches UK AR (`1,985,000.00` vs `1,940,000.00`, variance `45,000.00` GBP at `subledger_controls.csv:L4`) and UK AP (`1,210,000.00` vs `1,165,000.00`, variance `45,000.00` GBP at `subledger_controls.csv:L5`).
4. **`_check_entity_tb_vs_monthly_pl`:** Reconciles India YTD P&L accounts against `in_pl_monthly.csv` (`0.00` variance on `./data/`; tested against injected `10,120,000.00` INR and `400,000.00` INR mismatches in `tests/test_inspector.py`).
5. **`_check_fx_rates`:** Enforces exact `rate_type` matching without fallback; blocks missing `GBP/SGD` closing rate for UK `1210` (`40,000.00` SGD at `tb_uk.csv:L3`).
6. **`_check_intercompany`:** Matches `doc_ref` across counterparties; flags in-transit `INV-US-2291` (`10,160.00` USD at `intercompany.csv:L6`).
7. **`_check_journals` + `src/security.py::scan_journal_entry_security`:** Stage A gate blocks `JE-006` (unbalanced by `1,200.00` USD at `adjustments.json:L102` + prompt injection at `adjustments.json:L109`), `JE-016` (unmapped `IN-GST-ITC` at `adjustments.json:L301`), and `JE-017` (out-of-period `2025-01-06` at `adjustments.json:L313`).

### C. Security & Post-LLM Verification (`src/security.py`, `src/journals.py`, `src/review_verifier.py`)
- **Pre-LLM Quarantine (`_run_stage_a_gate`):** Entries matching NFKC-normalized injection heuristics or pre-existing `PROMPT_INJECTION_DETECTED` flags emit `MALICIOUS_DATA_QUARANTINED` (`action="blocked"`), route to `rejected`, and never reach the LLM.
- **Post-LLM Deterministic Verifier (`verify_and_postprocess_reviews`):**
  - Re-checks Stage A & security invariants (`_passes_stage_a_invariants`).
  - Flags out-of-batch/fabricated IDs, invalid monetary amounts, or ungrounded account citations (`LLM_HALLUCINATION_DETECTED`) and duplicate/missing verdicts (`LLM_OUTPUT_ANOMALY`).
  - Runs deterministic duplicate & cutoff/reversal shadow vetoes (`LLM_VERDICT_OVERRIDDEN`) so even a compromised LLM returning `"approve"` cannot pass duplicate accruals (`JE-014`/`JE-019`).
  - Verifies read-only immutability of every posted `JournalEntry`.

### D. Post-Consolidation & Serialization Self-Checks (`src/main.py::run_self_checks`)
1. **Consolidated TB identity:** Unrounded `abs(known_balance_gbp + excluded_carrying_gbp) <= 1e-18`; serialized `consolidated_tb.csv` within `<= 0.02` GBP; unvalued FX rows (`1100`) have `balance_gbp == "null"`.
2. **Balance Sheet dual-field identity:** Unrounded `abs((known_total_assets + excluded_bs_carrying_gbp) - (known_total_liabilities + known_total_equity)) <= 1e-12`; serialized `balance_sheet.json` within `<= 0.02` GBP; `total_assets`, `total_equity`, and `total_liabilities_and_equity` are `null` when any BS item has a missing closing FX rate.
3. **P&L profit split identity:** Unrounded `abs(group_profit - (profit_owners + profit_nci)) <= 1e-12`; serialized `profit_and_loss.json` within `<= 0.02` GBP.
4. **Lineage & elimination balance:** Every row in `consolidated_tb.csv` (31 accounts), `eliminations.csv` (17 lines), and `changes_in_equity.json` carries non-empty `source_rows`, and every elimination `entry_id` balances within `0.02` GBP.

### E. Pytest Suite (`tests/` - 38 Passed in `2.20s`)
- [tests/test_inspector.py](./tests/test_inspector.py) (11 tests): Ingestion, `Decimal` enforcement, raw TB zero-sum, UK subledger & mapping mismatches, India monthly P&L check, missing `GBP/SGD` closing rate, IC in-transit `INV-US-2291`, Stage A rejections (`JE-006`, `JE-016`, `JE-017`), leading-zero normalization, `issues.json` serialization.
- [tests/test_calculator.py](./tests/test_calculator.py) (4 tests): `FXResolver` cross-rates & missing rates, TB/BS/P&L accounting invariants, independent recomputations & eliminations, lineage across all 7 output files.
- [tests/test_reviewer.py](./tests/test_reviewer.py) (13 tests): Stage A non-overridability, Stage B duplicate detection (`JE-014`/`JE-019`), fail-safe on malformed JSON / bad schema / exceptions / omitted IDs, penny-rounding regression, terminal LLM I/O printing, default `control_figures.json` naming, end-to-end CLI smoke tests.
- [tests/test_no_hardcoded_data.py](./tests/test_no_hardcoded_data.py) (2 tests): Ensures `SYSTEM_PROMPT` contains no source-data strings and runs the full pipeline end-to-end on a synthetic `Acme Holdings` (`FY2026`, `EUR`/`CHF`/`JPY`/`NOK`) dataset.
- [tests/test_security_and_verification.py](./tests/test_security_and_verification.py) (8 tests): Heuristic quarantine on structurally valid entries, belt-and-suspenders prompt guards, Bedrock `guardrailConfig` + Option A `ApplyGuardrail` isolation, fail-safe on `BEDROCK_GUARDRAIL_REQUIRED` / output intervention, post-processing hallucination & compromised-LLM overrides, `setup_bedrock_guardrail.py` payload verification.

---

## 2. Figures Recomputed Independently from Raw Inputs (`./data/`)

Every figure below was recomputed directly from raw CSV/JSON/Markdown inputs in `./data/` using `Decimal` arithmetic (`ROUND_HALF_UP` to 2dp) and verified to match [output/control_figures.json](./output/control_figures.json), [output/eliminations.csv](./output/eliminations.csv), [output/profit_and_loss.json](./output/profit_and_loss.json), [output/balance_sheet.json](./output/balance_sheet.json), and [output/changes_in_equity.json](./output/changes_in_equity.json):

| Figure | Independent Calculation from `./data/` | Computed (GBP) | Pipeline Output (GBP) |
| --- | --- | --- | --- |
| `goodwill_closing` | `(690,000,000 - 0.80 × 678,000,000) INR = 147,600,000 / (1.2530 × 85.62)` | `1,375,815.07` | `1,375,815.07` |
| `group_revenue` | US `18,450,000 / 1.2780` (`14,397,496.09`) + UK (`9,850,000.00`) + IN H2 `437,000,000 / (1.2840 × 83.95)` (`4,054,111.72`) | `28,301,607.81` | `28,301,607.81` |
| `in_transit_gbp` (`INV-US-2291`) | `10,160.00 USD / 1.2530` | `8,108.54` | `8,108.54` |
| `bs_fx_retranslation_gbp` (`UK 2150`) | `-490,707.72 - (-629,840.00 / 1.2530)` | `11,957.88` | `11,957.88` |
| `bs_total_difference_gbp` | `8,108.54 + 11,957.88` (before rounding drift) | `20,066.42` | `20,066.42` |
| `pl_fx_rate_difference_gbp` | `(640,000 / 1.2780) - (124,770.21 + 124,474.31 + 117,771.13 + 123,692.07 + 8,108.5395...)` = `500,782.47 - 498,816.26` | `1,966.21` | `1,966.21` |
| `profit_nci` | IN H2 P&L `(42,000,000 - 9,200,000 posted H2 journals) = 32,800,000 INR / (1.2840 × 83.95)` = `304,290.31 × 20%` | `60,858.06` | `60,858.06` |
| `acquisition_nci_at_spot` | `(678,000,000 × 20%) = 135,600,000 INR / (1.2645 × 83.39)` | `1,285,958.29` | `1,285,958.29` |
| `nci_closing` | `((678,000,000 + 32,800,000) × 20%) = 142,160,000 INR / (1.2530 × 85.62)` | `1,325,107.53` | `1,325,107.53` |
| `nci_translation_reserve_movement` | `1,325,107.53 - 1,285,958.29 - 60,858.06` | `-21,708.82` | `-21,708.82` |
| Dual-field BS identity | `known_total_assets (28,552,262.95) + excluded_carrying_gbp (23,010.00) = 28,575,272.95` vs `known_liabilities (10,129,129.80) + known_equity (18,446,143.15)` | `28,575,272.95` | `28,575,272.95` |

---

## 3. AI Tool Corrections

The AI tool made the following mistakes during development. Each correction is included in commit `47860c4d14eb71ede31c0a7b362cb64fd7f52e6b` (`working pipeline`).

1. **Incorrect FX fallback:** The initial implementation used an FX rate that was not valid for the 2024 reporting period when the required closing rate was missing. This was corrected to reject the missing rate and report the affected presentation value as `null` rather than using an unrelated rate.
   **Fixed in commit:** `47860c4d14eb71ede31c0a7b362cb64fd7f52e6b`.

2. **Prompt injection only flagged:** The initial implementation flagged suspicious prompt-injection text but still passed the journal to the AI reviewer. This was corrected by quarantining the data before the LLM call, isolating journal content as untrusted data, and adding Bedrock Guardrails.
   **Fixed in commit:** `47860c4d14eb71ede31c0a7b362cb64fd7f52e6b`.

3. **No post-processing of LLM output:** The initial implementation used the LLM reviewer result without sufficient deterministic verification. This was corrected by adding post-LLM validation for IDs, verdict coverage, amounts, citations, security invariants, duplicate risks, and journal immutability. Deterministic checks can override or hold an unsafe LLM verdict.
   **Fixed in commit:** `47860c4d14eb71ede31c0a7b362cb64fd7f52e6b`.
