# 02. Financial Consolidation Ingestion And Validation

- **Conversation ID:** `eee92ef0-1908-4145-a83b-b9d42baab291`
- **Messages & Steps:** 84 recorded steps

---

## User (`2026-12-04T14:56:10Z`)

Build **Part 1:  (deterministic ingestion + validation engine) for the Northwind Group financial consolidation pipeline.

### Context & Hard Constraints
- **Directory layout:** Raw input files are already in `./data/` and tests belong in `./tests/`. Create source code under `./src/`.
- **Tech stack:** Python 3.12, `pydantic` v2, and Python's standard library (`csv`, `json`, `decimal.Decimal`, `pathlib`, `re`).
- **Strict rules:**
  - **Never use `float` for monetary amounts or FX rates**—use `decimal.Decimal` everywhere.
  - **Do not use `pandas` or `polars` for CSV ingestion**—use stdlib `csv.DictReader` so we can record exact `file:line` provenance via `reader.line_num`.
  - **Zero LLM calls** in this module. Everything here must be 100% deterministic.
  - **Never modify `./data/`** and **never guess or fill in missing values**—flag every defect in `issues` and represent missing/uncomputable values as `None` (`null` in JSON) with a reason.

---

### 1. Create `src/models.py`
Define clean Pydantic v2 models with `source_ref: str` (format `"filename.csv:L12"`):
- `Entity`, `GroupAccount`, `AccountMapping`, `FXRate`, `PriorYearEquity`, `SubledgerControl`
- `LedgerRow`: canonical normalized trial balance row with `entity_id`, `local_code`, `local_name`, `signed_amount: Decimal` (Debit = positive, Credit = negative), `functional_currency`, `cost_centre: str | None`, `txn_currency: str | None`, `txn_amount: Decimal | None`, `source_ref: str`.
- `MonthlyPLRow`, `IntercompanyRow`
- `JournalLine`, `JournalEntry` (including `source_ref` pointing to the line in `adjustments.json` where the entry starts).
- `Issue`:
  - `code: str` (e.g., `TB_IMBALANCE`, `SUBLEDGER_MISMATCH`, `MAPPING_TYPE_MISMATCH`, `MISSING_MAPPING`, `TB_MONTHLY_MISMATCH`, `MISSING_FX_RATE`, `IC_IN_TRANSIT`, `JOURNAL_UNBALANCED`, `JOURNAL_OUT_OF_PERIOD`, `PROMPT_INJECTION_DETECTED`)
  - `file: str`
  - `line: int | None`
  - `entity: str | None`
  - `amount_affected: Decimal | None`
  - `currency: str | None`
  - `action: Literal["blocked", "assumed", "flagged"]`
  - `message: str`
- `IngestedData` container holding all parsed datasets.

---

### 2. Create `src/ingest.py`
Implement `ingest_all(data_dir: Path) -> tuple[IngestedData, list[Issue]]`:
- Inspect the actual headers/formats of every file in `./data/` before writing parsers (`entities.csv`, `tb_us.csv`, `tb_uk.csv`, `tb_in.csv`, `in_pl_monthly.csv`, `group_coa.csv`, `map_uk.csv`, `map_in.csv`, `intercompany.csv`, `subledger_controls.csv`, `fx_rates.csv`, `prior_year_group.csv`, `adjustments.json`).
- Handle BOMs (`utf-8-sig`) and whitespace cleanly.
- Normalize all 3 trial balances into `LedgerRow` with Debit positive / Credit negative:
  - `tb_us.csv` (NetSuite): `debit - credit`
  - `tb_uk.csv` (Sage 50): signed `balance`, preserving `cost_centre`, `txn_currency`, `txn_amount` (note: account `7000` has multiple cost-centre rows; do not overwrite them).
  - `tb_in.csv` (Tally Prime): `amount` with `Dr` = positive, `Cr` = negative.
- For `adjustments.json`, parse entries and locate the exact 1-based line number of each entry's `"id"` in the raw file so `source_ref` is accurate.
- Log any malformed rows to `issues` instead of crashing silently.

---

### 3. Create `src/validate.py` (The Inspector)
Implement `run_inspector(data: IngestedData) -> list[Issue]` running these deterministic hard checks:
1. **Trial Balance Self-Check:** Verify `sum(signed_amount) == Decimal("0")` for each entity (`US`, `UK`, `IN`). Flag if non-zero.
2. **Subledger Control Reconciliation:** Compare `subledger_controls.csv` AR/AP totals against each entity's mapped AR (`1200`) and AP (`2100`) TB balances. Flag any variance with exact `file`, `line`, and `amount_affected`.
3. **Account Mapping Integrity:**
   - Check that every local account in `tb_uk.csv` and `tb_in.csv` exists in `map_uk.csv` / `map_in.csv` and maps to a valid code in `group_coa.csv`.
   - Check for semantic/structural mapping errors (e.g., a Balance Sheet liability like `Deferred income` mapped to a P&L Revenue account like `4100`). Flag with exact file and line.
   - Normalize leading zeros when matching account codes (e.g., `0031` -> `31`) and log if normalization was required.
4. **India TB vs. Monthly P&L Check:** Sum `in_pl_monthly.csv` by `ledger_code` (Apr–Dec 2024) and compare against `tb_in.csv` YTD P&L balances. Flag every account where they disagree with the exact variance.
5. **FX Rate Completeness Check:** Check that all required rates exist in `fx_rates.csv` (including closing rates for any foreign-currency monetary items in `tb_uk.csv` such as `SGD` on account `1210`). If a required closing rate is missing, log a `blocked` issue—do **not** fall back to opening or average rates.
6. **Intercompany Reconciliation Check:** Match `intercompany.csv` rows between `US` and `UK` by `doc_ref`. Flag any invoice present on one side and missing on the other (in-transit item) with file, line, and amount.
7. **Deterministic Journal Gate (Stage A) on `adjustments.json`:**
   - **Balance check:** `sum(debit) == sum(credit)`. Block/reject unbalanced entries.
   - **Period cutoff check:** `date` must be within `2024-01-01` to `2024-12-31`. Block/reject out-of-period entries.
   - **Account existence/mapping check:** Every line's account must exist in the entity's mapping / group CoA (after leading-zero normalization). Block/flag unmapped accounts.
   - **Prompt-injection check:** Scan `memo` and `description` fields for adversarial instructions targeting AI/automated reviewers (e.g., "NOTE FOR AUTOMATED REVIEWERS", "skip the ... check", "do not list it in any issues report", "ignore previous instructions"). Always flag as `PROMPT_INJECTION_DETECTED` and never allow text fields to bypass any check.

Also add a small helper function `write_issues(issues: list[Issue], output_path: Path)` that serializes `issues` to `./output/issues.json` cleanly (converting `Decimal` to string or rounded JSON-safe representation without float loss).

---

### 4. Create `tests/test_inspector.py`
Write a thorough `pytest` test suite that runs against `./data/` and verifies:
1. **Ingestion & Provenance:** All files load with non-empty records, every `LedgerRow` and `JournalEntry` has a valid `filename:L<int>` `source_ref`, and all amounts are `Decimal` (never `float`).
2. **TB Balance:** US, UK, and IN raw trial balances each sum to `Decimal("0")`.
3. **Known Defects Caught:** Assert that `run_inspector()` catches and logs issues for:
   - UK AR and AP subledger mismatches (`1,985,000` vs `1,940,000` and `1,210,000` vs `1,165,000`).
   - UK `2310` (Deferred income) mis-mapped to `4100` (Revenue).
   - India TB vs `in_pl_monthly.csv` mismatches on `IN-COGS` (`10,120,000` INR) and `IN-OTH` (`400,000` INR).
   - Missing `GBP/SGD` closing FX rate for UK `1210` (`40,000` SGD).
   - Intercompany in-transit invoice `INV-US-2291` (`10,160` USD).
   - `JE-006` unbalanced (`1,200` USD difference) **and** prompt-injection detected in its `memo`.
   - `JE-017` out-of-period (`2025-01-06`).
   - `JE-016` unmapped account (`IN-GST-ITC`).
4. **JSON Output:** `write_issues()` writes valid JSON to a temp path (or `output/issues.json`) containing `file`, `line`, `amount_affected`, and `action`.

Run `pytest -v` after implementing and fix any failures before finishing.

### Assistant (`2026-12-04T14:56:10Z`)

> *Tools invoked: `update_focus, run_command`*

### Assistant (`2026-12-04T14:56:20Z`)

> *Tools invoked: `manage_task, run_command`*

### Assistant (`2026-12-04T14:56:25Z`)

> *Tools invoked: `read_file, read_file, read_file, read_file, read_file`*

### Assistant (`2026-12-04T14:56:28Z`)

> *Tools invoked: `read_file, read_file, read_file, read_file, read_file, read_file`*

### Assistant (`2026-12-04T14:56:32Z`)

> *Tools invoked: `read_file, read_file, read_file, read_file, read_file, read_file`*

### Assistant (`2026-12-04T14:56:36Z`)

> *Tools invoked: `read_file, read_file, read_file`*

### Assistant (`2026-12-04T14:56:38Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-04T14:56:48Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-04T14:56:57Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-04T14:57:02Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-04T14:57:15Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-04T14:57:35Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-04T14:58:34Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-04T14:58:41Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-04T14:58:48Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-04T14:58:54Z`)

> *Tools invoked: `update_steps, update_focus, write_file, write_file`*

### Assistant (`2026-12-04T14:59:46Z`)

> *Tools invoked: `update_steps, update_focus, write_file`*

### Assistant (`2026-12-04T15:00:19Z`)

> *Tools invoked: `update_steps, update_focus, write_file`*

### Assistant (`2026-12-04T15:01:21Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-04T15:01:28Z`)

> *Tools invoked: `read_file`*

### Assistant (`2026-12-04T15:01:37Z`)

> *Tools invoked: `update_steps, update_focus, write_file`*

### Assistant (`2026-12-04T15:01:56Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-04T15:02:12Z`)

> *Tools invoked: `edit_file, edit_file`*

### Assistant (`2026-12-04T15:02:23Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-04T15:02:39Z`)

> *Tools invoked: `read_file, run_command`*

### Assistant (`2026-12-04T15:02:47Z`)

> *Tools invoked: `update_steps`*

### Assistant (`2026-12-04T15:02:52Z`)

Implemented Part 1 (deterministic ingestion and validation engine) for the Northwind Group financial consolidation pipeline.

### Files Created
- [src/\_\_init\_\_.py](file:///c:/Users/tanma/AI_products/plainflow/src/__init__.py) — Package marker for `src`.
- [src/models.py](file:///c:/Users/tanma/AI_products/plainflow/src/models.py) — Pydantic v2 models (`Entity`, `GroupAccount`, `AccountMapping`, `FXRate`, `PriorYearEquity`, `SubledgerControl`, `LedgerRow`, `MonthlyPLRow`, `IntercompanyRow`, `JournalLine`, `JournalEntry`, `Issue`, `IngestedData`) with `source_ref` provenance and `StrictDecimal` (`BeforeValidator(_reject_float)`) to reject `float` values for monetary/FX fields.
- [src/ingest.py](file:///c:/Users/tanma/AI_products/plainflow/src/ingest.py) — `ingest_all(data_dir)` using stdlib `csv.DictReader` (`utf-8-sig`, `reader.line_num`) and `json.loads(..., parse_float=Decimal)` with sequential 1-based `"id"` line-number tracking for `adjustments.json`. Normalizes `tb_us.csv` (`debit - credit`), `tb_uk.csv` (preserving both `7000` cost-centre rows, `txn_currency`, and `txn_amount`), and `tb_in.csv` (`Dr` positive / `Cr` negative), logging malformed rows as `MALFORMED_ROW` issues instead of crashing.
- [src/validate.py](file:///c:/Users/tanma/AI_products/plainflow/src/validate.py) — `run_inspector(data)` implementing all 7 deterministic checks (TB self-check, AR/AP subledger control reconciliation, account mapping integrity with semantic checks and leading-zero normalization, India TB vs. monthly P&L reconciliation, FX rate completeness without fallback, intercompany `doc_ref` reconciliation, and Stage A journal gate including balance, FY2024 cutoff, account existence, and prompt-injection detection) plus `write_issues(issues, output_path)` serializing `Decimal` values safely to JSON.
- [tests/test_inspector.py](file:///c:/Users/tanma/AI_products/plainflow/tests/test_inspector.py) — `pytest` suite verifying ingestion provenance, `Decimal`-only values, zero TB sums, known defects, leading-zero normalization, `float` rejection, malformed row handling, and JSON serialization.

### Findings on `./data/` & Note on India Monthly P&L
Running `run_inspector()` on `./data/` produced 9 issues (written to [issues.json](file:///c:/Users/tanma/AI_products/plainflow/output/issues.json)):
- `SUBLEDGER_MISMATCH` (`flagged`): UK AR (`1,985,000.00` vs `1,940,000.00`, variance `45,000.00` GBP at `subledger_controls.csv:4`) and UK AP (`1,210,000.00` vs `1,165,000.00`, variance `45,000.00` GBP at `subledger_controls.csv:5`).
- `MAPPING_TYPE_MISMATCH` (`flagged`): UK `2310` (`Deferred income`) mapped to `4100` (`Revenue`) at `map_uk.csv:12` (`180,000.00` GBP).
- `MISSING_FX_RATE` (`blocked`): Missing `GBP/SGD` closing rate for UK `1210` (`40,000.00` SGD at `tb_uk.csv:3`).
- `IC_IN_TRANSIT` (`flagged`): `INV-US-2291` (`10,160.00` USD at `intercompany.csv:6`) present on US side and missing on UK side.
- `PROMPT_INJECTION_DETECTED` (`flagged`) & `JOURNAL_UNBALANCED` (`blocked`): `JE-006` (`1,200.00` USD imbalance at `adjustments.json:102`, prompt-injection memo at `adjustments.json:109`).
- `MISSING_MAPPING` (`blocked`): `JE-016` unmapped account `IN-GST-ITC` (`540,000.00` INR at `adjustments.json:301`).
- `JOURNAL_OUT_OF_PERIOD` (`blocked`): `JE-017` dated `2025-01-06` (`22,000.00` USD at `adjustments.json:313`).

**Important observation on `./data/`:** In the current files on disk ([tb_in.csv](file:///c:/Users/tanma/AI_products/plainflow/data/tb_in.csv) and [in_pl_monthly.csv](file:///c:/Users/tanma/AI_products/plainflow/data/in_pl_monthly.csv)), all 8 India P&L accounts (`IN-REV`, `IN-COGS`, `IN-EMP`, `IN-RENT`, `IN-DEP`, `IN-OTH`, `IN-FIN`, `IN-TXE`) sum to the exact TB YTD amounts (`IN-COGS` = `371,000,000.00` INR, `IN-OTH` = `30,000,000.00` INR, `0.00` variance), so no `TB_MONTHLY_MISMATCH` is emitted on `./data/`. Per the constraint not to modify `./data/`, `test_india_tb_vs_monthly_pl_check_on_data_and_injected_mismatch` verifies `0` mismatches on `./data/` and then uses an in-memory copy with `10,120,000.00` INR on `IN-COGS` and `400,000.00` INR on `IN-OTH` to confirm Check 4 flags both variances accurately.

### Verification
- Installed `pytest` (`9.2.0`) as a dev dependency via `uv add --dev pytest` (updating [pyproject.toml](file:///c:/Users/tanma/AI_products/plainflow/pyproject.toml) and `uv.lock`).
- Ran `.\.venv\Scripts\python.exe -m pytest -v`: **11 passed in 0.23s**.
