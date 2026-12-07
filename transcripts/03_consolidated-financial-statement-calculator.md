# 03. Consolidated Financial Statement Calculator

- **Conversation ID:** `6f81185a-6862-4296-968a-1e0300be25ad`
- **Messages & Steps:** 107 recorded steps

---

## User (`2026-12-04T23:35:48Z`)

Build **Part 2: The Calculator** (deterministic FX, intercompany elimination, acquisition accounting, consolidation, and statement generation) on top of Part 1 (`src/models.py`, `src/ingest.py`, `src/validate.py`).

### Hard Constraints
- **100% deterministic Python** — zero LLM calls in this part.
- **Full `Decimal` precision everywhere** — NEVER use `float`, and **NEVER round intermediate FX rates or amounts**. Round to 2 decimal places (`ROUND_HALF_UP`) **only** when serializing final outputs to JSON/CSV.
- **Strict provenance:** Every balance in `consolidated_tb.csv` and every entry in `eliminations.csv` must carry the exact list of `source_ref`s (e.g., `tb_us.csv:L4`, `adjustments.json:L15`, `intercompany.csv:L6`) that contributed to it.
- **Honest `null`s:** If a figure cannot be determined because an input is missing (e.g., `GBP/SGD` closing rate for UK `1210`), never invent or fall back to another rate—output `null` with a clear reason in `control_figures_<initials>.json` and log it in `issues.json`.

---

### 1. Create `src/fx.py`
Implement an `FXResolver` class backed by `IngestedData.fx_rates`:
- `get_rate(base: str, quote: str, rate_type: str) -> Decimal | None`
  - Direct lookup first (note convention: `GBP/USD` is USD per 1 GBP; `USD/INR` is INR per 1 USD).
  - Cross-rate lookup per `group_policies.md` Rule 2: when `GBP/INR` is requested, multiply `GBP/USD` × `USD/INR` of the **exact same `rate_type`** (`closing`, `h2_average`, `average`, `spot`, `opening`).
  - If a required rate is missing (like `GBP/SGD` `closing`), return `None` — never fall back to `average` or `opening`.
- `to_gbp(amount: Decimal, currency: str, rate_type: str) -> Decimal | None`
  - If `currency == "GBP"`, return `amount`.
  - Otherwise divide `amount` by `get_rate("GBP", currency, rate_type)` at full `Decimal` precision.

---

### 2. Create `src/consolidate.py`
Implement `consolidate(data: IngestedData, approved_journals: list[JournalEntry], issues: list[Issue]) -> ConsolidationResult`:
1. **Apply Approved Journals & Fix/Document Mappings:**
   - Post only `approved_journals` to each entity's local trial balance (preserving each journal's `source_ref` in lineage).
   - Map UK and India local accounts to Group CoA codes (normalize leading zeros like `0031` -> `31`).
   - For UK `2310` (*Deferred income*, mis-mapped to `4100` in `map_uk.csv`), remap it to `2300` (Deferred income, BS Liability) and ensure the override is logged in `issues.json` with `action="assumed"` (or keep it configurable and clearly documented).
2. **Foreign Currency Items Inside Entity Books (Policy 3):**
   - **UK `1210` (Bank - DBS SGD, `40,000` SGD):** Closing `GBP/SGD` rate is missing -> do NOT guess. Keep the un-retranslated carrying amount (or explicitly exclude/document per your policy in `issues.json`), and set `sgd_bank_gbp` in `control_figures` to `{"value": None, "reason": "Missing GBP/SGD closing rate at 31-12-2024 in fx_rates.csv"}`.
   - **UK `2150` (Due to Northwind Inc, `-629,840` USD):** Retranslate at `GBP/USD` closing (`1.253`) and book the FX retranslation difference to group account `7300` (Foreign exchange differences).
3. **Intercompany Reconciliation & Elimination (Policy 5):**
   - Reconcile `intercompany.csv` between US and UK by `doc_ref`.
   - Identify `INV-US-2291` (`10,160` USD, `31-12-2024`) as an **item in transit** recorded by US but missing in UK.
   - Record the in-transit item on UK's books at the closing rate (`10,160 / 1.253` GBP): Dr `6300` (Management charges), Cr `2150` (Due to Northwind Inc).
   - Eliminate US `1250` (IC Receivable) against UK `2150` (IC Payable) in full on the Balance Sheet.
   - Eliminate US `4200` (IC Revenue, translated at FY2024 average) against UK `6300` (IC Expense) in full on the P&L, booking any remaining FX translation difference on the P&L elimination to group account `7300`.
   - Record every elimination entry with its exact `source_rows` in `eliminations` (for `eliminations.csv`).
   - Record `intercompany_difference` broken down by cause: (a) in-transit invoice `INV-US-2291`, (b) FX retranslation/rate differences.
4. **India Mid-Year Acquisition (1 July 2024) — Policy 4 & `acquisition_note.md`:**
   - **Post-acquisition P&L only:** Include only **Jul–Dec 2024** India P&L (from `in_pl_monthly.csv` + approved India year-end journals) translated at `GBP/INR` **H2 average** (`1.284 * 83.95`). Do NOT include Apr–Jun 2024 pre-acquisition P&L in group P&L.
   - **Goodwill (in INR, retranslated at closing):**
     - Consideration = `690,000,000` INR.
     - Net assets at completion (1 Jul 2024) = `678,000,000` INR (`250M` share capital + `410M` opening reserves + `18M` Apr–Jun profit).
     - Proportionate NCI (20%) = `135,600,000` INR; Parent share (80%) = `542,400,000` INR.
     - Goodwill = `690,000,000 - 542,400,000 = 147,600,000` INR -> retranslate at `31-12-2024` closing rate (`1.253 * 85.62`) into group account `1700` (Goodwill).
   - **Eliminate Investments:** Eliminate US `1600` (Investment in UK) and US `1610` (Investment in India) against subsidiaries' pre-acquisition share capital and reserves, recording all elimination rows and source refs.
   - **NCI (Account `3400`):** Compute `profit_nci` (20% of India post-acquisition profit in GBP) and `nci_closing` (20% of India closing net assets in GBP at closing rate, or opening NCI + NCI profit + NCI share of FX translation reserve — verify both tie out).
5. **Translate & Aggregate Remaining Balances (Policy 2):**
   - **US:** Assets & Liabilities at `closing` (`1.253`); Income & Expenses at `FY2024 average` (`1.278`).
   - **UK:** Already in GBP.
   - **India:** Assets & Liabilities at `closing` (`1.253 * 85.62`); Post-acq P&L at `H2 average` (`1.284 * 83.95`).
   - **Opening Group Equity:** Anchor to `prior_year_group.csv` (`3100`: `1,250,000`, `3200`: `12,604,747.93`, `3300`: `412,350`, `3400`: `0`).
   - **Translation Reserve (`3300`):** Compute the exact FX translation difference attributable to owners of the parent and track `translation_reserve_movement`.

---

### 3. Create `src/statements.py`
Implement writers that round to 2 decimal places **only at output** and write to `./output/`:
- `consolidated_tb.csv`: columns `account_code, account_name, account_type, statement, balance_gbp, source_rows`.
- `balance_sheet.json`: structured Assets, Liabilities, Equity (including `3300` Translation Reserve and `3400` NCI), and totals.
- `profit_and_loss.json`: Revenue, Expenses, Group Profit, split into `profit_owners` and `profit_nci`.
- `changes_in_equity.json`: Opening balances (from `prior_year_group.csv`), movements (profit, translation reserve movement, acquisition NCI), and Closing balances.
- `eliminations.csv`: every elimination entry with `entry_id, description, account_code, amount_gbp, source_rows`.
- `control_figures_<initials>.json`: exact 12 keys required by the appendix (`group_revenue`, `group_profit`, `profit_owners`, `profit_nci`, `nci_closing`, `goodwill_closing`, `translation_reserve_movement`, `total_assets`, `total_equity`, `intercompany_difference`, `sgd_bank_gbp`, `journals`).

---

### 4. Create `tests/test_calculator.py`
Write `pytest` tests verifying:
1. **Accounting Invariants:**
   - Consolidated Trial Balance sums to `0.00` (within `0.02` GBP rounding tolerance).
   - `total_assets == total_liabilities + total_equity` (within rounding tolerance).
   - `group_profit == profit_owners + profit_nci`.
2. **Independent Recomputation Checks:**
   - `goodwill_closing` equals `round(Decimal("147600000") / (Decimal("1.253") * Decimal("85.62")), 2)` (`1375809.40` GBP).
   - Intercompany Balance Sheet (`1250`, `2150`) and P&L (`4200`, `6300`) net to `0.00` after elimination.
   - `sgd_bank_gbp` is `None` (`null`) with a non-empty reason (never guessed).
3. **Lineage & Output Checks:**
   - Every row in `consolidated_tb.csv` and `eliminations.csv` has non-empty `source_rows`.
   - All 7 required files are generated in `./output/` with valid JSON/CSV structure.

Run `pytest -v` and fix any failures before finishing.

### Assistant (`2026-12-04T23:35:48Z`)

> *Tools invoked: `update_focus, run_command, read_file, read_file, read_file, read_file`*

### Assistant (`2026-12-04T23:36:00Z`)

> *Tools invoked: `read_file, read_file, read_file, read_file, read_file, read_file`*

### Assistant (`2026-12-04T23:36:05Z`)

> *Tools invoked: `read_file, read_file, read_file, read_file, read_file, read_file`*

### Assistant (`2026-12-04T23:36:09Z`)

> *Tools invoked: `read_file, read_file, read_file, read_file, read_file, read_file`*

### Assistant (`2026-12-04T23:36:15Z`)

> *Tools invoked: `read_file, read_file, read_file, read_file`*

### Assistant (`2026-12-04T23:36:26Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-04T23:36:43Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-04T23:36:52Z`)

> *Tools invoked: `read_file, run_command`*

### Assistant (`2026-12-04T23:36:58Z`)

> *Tools invoked: `read_file`*

### Assistant (`2026-12-04T23:37:03Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-04T23:38:05Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-04T23:38:23Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-04T23:38:42Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-04T23:38:50Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-04T23:39:08Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-04T23:39:33Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-04T23:39:45Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-04T23:40:36Z`)

> *Tools invoked: `update_steps`*

### Assistant (`2026-12-04T23:41:27Z`)

> *Tools invoked: `update_focus, write_file`*

### Assistant (`2026-12-04T23:41:36Z`)

> *Tools invoked: `update_steps, update_focus, edit_file`*

### Assistant (`2026-12-04T23:41:55Z`)

> *Tools invoked: `update_steps, update_focus, write_file`*

### Assistant (`2026-12-04T23:43:15Z`)

> *Tools invoked: `update_steps, update_focus, write_file`*

### Assistant (`2026-12-04T23:43:43Z`)

> *Tools invoked: `update_steps, update_focus, write_file`*

### Assistant (`2026-12-04T23:44:03Z`)

> *Tools invoked: `update_focus, run_command`*

### Assistant (`2026-12-04T23:44:13Z`)

> *Tools invoked: `edit_file`*

### Assistant (`2026-12-04T23:44:34Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-04T23:44:43Z`)

> *Tools invoked: `read_file, read_file, read_file, read_file, read_file, read_file`*

### Assistant (`2026-12-04T23:44:48Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-04T23:44:59Z`)

> *Tools invoked: `edit_file, write_file`*

### Assistant (`2026-12-04T23:45:07Z`)

> *Tools invoked: `update_focus, run_command`*

### Assistant (`2026-12-04T23:45:16Z`)

> *Tools invoked: `read_file`*

### Assistant (`2026-12-04T23:45:19Z`)

> *Tools invoked: `update_steps`*

### Assistant (`2026-12-04T23:45:23Z`)

Implemented **Part 2: The Calculator** as 100% deterministic Python using full `Decimal` precision throughout and rounding (`ROUND_HALF_UP`) only at CSV/JSON serialization.

### Changes Made
- **[src/fx.py](file:///c:/Users/tanma/AI_products/plainflow/src/fx.py)**: Implemented `FXResolver` (`get_rate`, `get_rate_with_sources`, `to_gbp`, `to_gbp_with_sources`) supporting direct lookups, exact-`rate_type` cross-rate multiplication (`GBP/USD × USD/INR`), `None` on missing rates without fallback, and `TypeError` on `float`.
- **[src/models.py](file:///c:/Users/tanma/AI_products/plainflow/src/models.py)**: Added `StrictDecimal` Part 2 models (`ConsolidatedTBRow`, `EliminationLine`, `SgdBankStatus`, `IntercompanyDifferenceBreakdown`, `JournalSummary`, `EquityBridge`, `ConsolidationResult`).
- **[src/consolidate.py](file:///c:/Users/tanma/AI_products/plainflow/src/consolidate.py)**: Implemented `filter_stage_a_approved_journals` and `consolidate`:
  - Applies only `approved_journals` (17 Stage-A valid journals; excluding `JE-006`, `JE-016`, `JE-017`) with exact `source_ref` lineage.
  - Remaps UK `2310` (*Deferred income*) from `4100` to `2300` (`MAPPING_OVERRIDE`, `action="assumed"`) and normalizes leading-zero codes.
  - Retains UK `1210` (`40,000` SGD) un-retranslated carrying amount (`23,010.00` GBP, `FX_CARRYING_AMOUNT_RETAINED`) and emits `null` for `sgd_bank_gbp` due to missing `GBP/SGD` closing rate.
  - Retranslates UK `2150` (`-629,840.00` USD) at `1.2530` (`11,957.88` GBP FX difference to `7300`), records in-transit `INV-US-2291` (`10,160.00` USD = `8,108.54` GBP at closing) on UK books, and eliminates IC BS (`1250`/`2150`) and P&L (`4200`/`6300`, `1,966.21` GBP FX difference to `7300`) in full.
  - Accounts for the 1 July 2024 India acquisition (80%): Jul–Dec post-acquisition P&L + H2 journals at `GBP/INR` H2 average (`1.2840 × 83.95`), Goodwill (`147,600,000` INR retranslated at `1.2530 × 85.62` = `1,375,815.07` GBP), investment eliminations (`1600`, `1610`), and NCI (`3400`, verified against spot + NCI profit + NCI FX).
  - Anchors opening equity to [prior_year_group.csv](file:///c:/Users/tanma/AI_products/plainflow/data/prior_year_group.csv) and reconciles `3300` Translation Reserve movement (`42,957.36` GBP) component-by-component.
- **[src/statements.py](file:///c:/Users/tanma/AI_products/plainflow/src/statements.py)**: Implemented `write_consolidated_tb`, `write_balance_sheet`, `write_profit_and_loss`, `write_changes_in_equity`, `write_eliminations`, `write_control_figures`, and `write_all_outputs`.
- **[main.py](file:///c:/Users/tanma/AI_products/plainflow/main.py)** & **[pyproject.toml](file:///c:/Users/tanma/AI_products/plainflow/pyproject.toml)**: Wired the deterministic pipeline entrypoint and configured `pythonpath = ["."]` for `pytest`.
- **[tests/test_calculator.py](file:///c:/Users/tanma/AI_products/plainflow/tests/test_calculator.py)**: Added `pytest` tests for FX resolution, accounting invariants, independent goodwill/IC/`sgd_bank_gbp`/override checks, lineage, and output generation.

### Verification & Key Outputs
Ran `.venv\Scripts\pytest.exe -v` (**15 passed**: 4 in [test_calculator.py](file:///c:/Users/tanma/AI_products/plainflow/tests/test_calculator.py) and 11 in [test_inspector.py](file:///c:/Users/tanma/AI_products/plainflow/tests/test_inspector.py)) and `.venv\Scripts\python.exe main.py`, generating all 7 files in `output/`:
- [consolidated_tb.csv](file:///c:/Users/tanma/AI_products/plainflow/output/consolidated_tb.csv)
- [balance_sheet.json](file:///c:/Users/tanma/AI_products/plainflow/output/balance_sheet.json)
- [profit_and_loss.json](file:///c:/Users/tanma/AI_products/plainflow/output/profit_and_loss.json)
- [changes_in_equity.json](file:///c:/Users/tanma/AI_products/plainflow/output/changes_in_equity.json)
- [eliminations.csv](file:///c:/Users/tanma/AI_products/plainflow/output/eliminations.csv)
- [control_figures_tm.json](file:///c:/Users/tanma/AI_products/plainflow/output/control_figures_tm.json)
- [issues.json](file:///c:/Users/tanma/AI_products/plainflow/output/issues.json)

Key reported figures in [control_figures_tm.json](file:///c:/Users/tanma/AI_products/plainflow/output/control_figures_tm.json) (note: exact unrounded `Decimal("147600000") / (Decimal("1.253") * Decimal("85.62"))` rounds to `1375815.07`, rather than `1375809.40`):
- `group_revenue`: `28301607.81`
- `group_profit`: `2795222.27` (`profit_owners`: `2734364.21`, `profit_nci`: `60858.06`)
- `goodwill_closing`: `1375815.07`
- `nci_closing`: `1325107.53`
- `translation_reserve_movement`: `42957.36`
- `total_assets`: `28575272.95`, `total_equity`: `18369527.02`
- `sgd_bank_gbp`: `{"value": null, "reason": "Missing GBP/SGD closing rate at 31-12-2024 in fx_rates.csv"}`
