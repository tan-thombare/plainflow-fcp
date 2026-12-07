# 11. Fixing Unknown FX Balance Sheet Values

- **Conversation ID:** `26ba9aac-53aa-4b2f-9830-6bd253a0cade`
- **Messages & Steps:** 119 recorded steps

---

## User (`2026-12-06T06:13:56Z`)

The UK SGD bank balance has no closing FX rate. The code records that its GBP value is unknown, but also retains the old £23,010 carrying amount in the balance sheet and includes it in reported totals. 
If a value is unknown it should be considered as null and not assumed. 
Tell me solutions for this

### Assistant (`2026-12-06T06:13:57Z`)

> *Tools invoked: `update_focus, run_command, run_command`*

### Assistant (`2026-12-06T06:14:12Z`)

> *Tools invoked: `read_file, read_file, read_file, read_file, read_file`*

### Assistant (`2026-12-06T06:14:17Z`)

> *Tools invoked: `read_file, read_file, read_file, read_file, read_file`*

### Assistant (`2026-12-06T06:14:22Z`)

> *Tools invoked: `read_file, read_file, read_file, read_file`*

### Assistant (`2026-12-06T06:14:26Z`)

> *Tools invoked: `run_command, read_file, read_file, read_file`*

### Assistant (`2026-12-06T06:14:34Z`)

> *Tools invoked: `read_file`*

### Assistant (`2026-12-06T06:14:38Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-06T06:14:51Z`)

> *Tools invoked: `read_file, read_file`*

### Assistant (`2026-12-06T06:14:55Z`)

> *Tools invoked: `read_file, read_file`*

### Assistant (`2026-12-06T06:15:13Z`)

### Why This Happens Today

1. **Step 1 loads the carrying amount unconditionally:** In [consolidate.py](file:///c:/Users/tanma/AI_products/plainflow/src/consolidate.py#L480-L498), every trial balance row’s `signed_amount` is summed into `local_balances`. That adds the `23010.00` GBP carrying value from [tb_uk.csv](file:///c:/Users/tanma/AI_products/plainflow/data/tb_uk.csv#L3) (`1210`, `40000.00 SGD`) into UK group account `1100` (`Cash and cash equivalents`).
2. **Step 2 flags the missing rate, but leaves the carrying amount in place:** When `fx.get_rate_object_with_sources("GBP", "SGD", "closing")` returns `None` ([fx_rates.csv](file:///c:/Users/tanma/AI_products/plainflow/data/fx_rates.csv#L12-L13) only has `opening` and `average`), [consolidate.py](file:///c:/Users/tanma/AI_products/plainflow/src/consolidate.py#L552-L603) emits `MISSING_FX_RATE` (`action="blocked"`) and `FX_CARRYING_AMOUNT_RETAINED` (`action="assumed"`), and sets `sgd_bank_gbp.value = None` in [control_figures.json](file:///c:/Users/tanma/AI_products/plainflow/output/control_figures.json#L25-L28). However, it never removes `23010.00` from `local_balances["UK"]["1100"]`, so `1100` (`7810225.90`), `total_assets` (`28575272.95`), `total_equity` (`18446143.15`), and `translation_reserve_movement` (`44456.11`) still include it.

### The Core Accounting Constraint

`tb_uk.csv` only balances to zero *because* `1210` is recorded at `23010.00` GBP. If you treat an unknown FX balance as `null` (neither `23010.00` nor `0.00`):
- Subtracting `23010.00` from `1100` without adjusting anything else breaks the double-entry assertions in [consolidate.py](file:///c:/Users/tanma/AI_products/plainflow/src/consolidate.py#L1341-L1345), [main.py](file:///c:/Users/tanma/AI_products/plainflow/src/main.py#L25-L57), [test_calculator.py](file:///c:/Users/tanma/AI_products/plainflow/tests/test_calculator.py#L78-L94), and [test_reviewer.py](file:///c:/Users/tanma/AI_products/plainflow/tests/test_reviewer.py#L290-L300) (`sum(consolidated_tb) == 0` and `total_assets == total_liabilities + total_equity`).
- Setting a `balance_gbp` or `total_assets` field to `None` requires relaxing `StrictDecimal` in [models.py](file:///c:/Users/tanma/AI_products/plainflow/src/models.py#L235) and [models.py](file:///c:/Users/tanma/AI_products/plainflow/src/models.py#L350-L352), plus `_fmt2` in [statements.py](file:///c:/Users/tanma/AI_products/plainflow/src/statements.py#L64-L66).

---

### Solution Options

#### 1. Dual-Field Reporting: Known Totals + `null` for Affected Totals *(Recommended if you still want partial statements)*
Treat any aggregate touched by a missing FX rate as `null` for its official total, while separately reporting the **known** portion (excluding `23010.00`).

- **How to implement:**
  1. In [consolidate.py](file:///c:/Users/tanma/AI_products/plainflow/src/consolidate.py#L552-L603), when `rate is None`, subtract `row.signed_amount` from `local_balances[ent_id][target_group]` (and record the excluded carrying amount and source ref in an `unvalued_fx_items` / `excluded_carrying_gbp` tracker instead of retaining it in `1100`). Stop emitting `FX_CARRYING_AMOUNT_RETAINED` (`action="assumed"`).
  2. In [models.py](file:///c:/Users/tanma/AI_products/plainflow/src/models.py#L335-L357) and [statements.py](file:///c:/Users/tanma/AI_products/plainflow/src/statements.py#L110-L160), make `total_assets` (and `1100`'s `amount_gbp`, or an explicit `has_unknown_fx` status) nullable (`None` → JSON `null`) whenever `unvalued_fx_items` is non-empty, while exposing `known_amount_gbp` (`7787215.90` for `1100`), `known_total_assets` (`28552262.95`), and an `unvalued_items` block listing `UK 1210: 40000.00 SGD` (`value_gbp: null`).
  3. Notice that `comp1_open_fx` in [consolidate.py](file:///c:/Users/tanma/AI_products/plainflow/src/consolidate.py#L1277-L1299) derives UK opening net assets from `-(SC + RE)`, which implicitly assumes the `23010.00` carrying asset exists in `total_equity` / `translation_reserve_movement`. Therefore, either also null `total_equity` and `translation_reserve_movement` when a BS item is unvalued, **or** explicitly verify the adjusted invariant in [consolidate.py](file:///c:/Users/tanma/AI_products/plainflow/src/consolidate.py#L1342), [main.py](file:///c:/Users/tanma/AI_products/plainflow/src/main.py#L41-L54), and tests:
     $$\text{known\_assets} + \text{excluded\_carrying\_gbp} - \text{total\_liabilities} = \text{total\_equity}$$
- **Pros:** Strictly enforces "unknown = null" with zero assumed numbers in `1100` or `total_assets`, preserves mathematical auditability of the rest of the group, and retains partial statements.
- **Cons:** Requires schema/formatter updates (`StrictDecimal | None` and CSV representation for `null`) and updates to [test_calculator.py](file:///c:/Users/tanma/AI_products/plainflow/tests/test_calculator.py) / [test_reviewer.py](file:///c:/Users/tanma/AI_products/plainflow/tests/test_reviewer.py).

---

#### 2. Strict `null` Propagation (Minimal Schema Change, No `known_*` Split)
Same subtraction of `row.signed_amount` in Step 2 as Option 1, but instead of adding `known_*` fields:
- Set account `1100` `balance_gbp = None` (or `null` in `balance_sheet.json` and blank/`NULL` in `consolidated_tb.csv`), `total_assets = None`, `translation_reserve_movement = None`, and `total_equity = None` whenever any BS account is blocked by a missing FX rate.
- In [consolidate.py](file:///c:/Users/tanma/AI_products/plainflow/src/consolidate.py#L1342), [main.py](file:///c:/Users/tanma/AI_products/plainflow/src/main.py#L25-L57), and the tests, skip numeric equality checks on nulled lines/totals when `MISSING_FX_RATE` is active (or check only non-null P&L/liability identities).
- **Pros:** Simplest conceptual model of "unknown propagates `null` to every dependent total."
- **Cons:** Leaves `Cash and cash equivalents`, `total_assets`, `total_equity`, and `translation_reserve_movement` completely `null` even though 99.9% of cash (`7,787,215.90` GBP) and assets (`28,552,262.95` GBP) are known.

---

#### 3. Fail-Closed (Halt Consolidation on `MISSING_FX_RATE`)
Treat `MISSING_FX_RATE` (`action="blocked"`) as a hard pipeline blocker before publishing financial statements:
- Run ingestion, validation, and Step 2 FX checks; if any `MISSING_FX_RATE` issue is raised, write `issues.json` (and optionally `control_figures.json` with `null` for affected figures) and **do not** emit `balance_sheet.json`, `consolidated_tb.csv`, or `changes_in_equity.json`.
- **Pros:** Guarantees no statement ever contains an assumed balance or an unbalanced total; minimal change to statement schemas or accounting identities.
- **Cons:** Blocks all group financial statement outputs until the missing rate is supplied, and breaks tests that expect all 7 output files on the current dataset (`tests/test_calculator.py::test_lineage_and_all_seven_output_files`).

---

#### 4. Fix at the Source Data / Policy Level (Once the Rate Is Available)
- Add the actual `2024-12-31` `GBP,SGD,closing` rate to [fx_rates.csv](file:///c:/Users/tanma/AI_products/plainflow/data/fx_rates.csv). Step 2 will then retranslate `40000.00 SGD` cleanly, post the FX gain/loss to `7300`, and populate `sgd_bank_gbp.value`.
- Note: Falling back to `opening` (`1.6830`) or `average` (`1.7120`) would also produce an assumed number and violates Policy 3 in [group_policies.md](file:///c:/Users/tanma/AI_products/plainflow/data/group_policies.md#L12-L14), so it should **not** be used unless policy explicitly allows it.

---

### Summary Recommendation

- If the pipeline **must** still generate outputs when `fx_rates.csv` is incomplete and you want strict "unknown = `null`" semantics, **Option 1 (Dual-Field Reporting)** is the cleanest engineering solution: `1100` excludes the `23,010.00` carrying value (`7,787,215.90` known), `total_assets` (and `sgd_bank_gbp.value`) is `null` rather than assumed, and the double-entry proof remains verifiable via `known_assets + excluded_carrying_gbp == liabilities + equity`.
- If incomplete financial statements should never be published at all, **Option 3 (Fail-Closed)** is the safest.

Let me know which approach you'd like to adopt and I can implement it and update the verification checks and tests.

---

## User (`2026-12-06T10:15:53Z`)

implement option 1

### Assistant (`2026-12-06T10:15:54Z`)

> *Tools invoked: `update_steps, update_focus, read_file, read_file, read_file, read_file`*

### Assistant (`2026-12-06T10:16:01Z`)

> *Tools invoked: `read_file, run_command`*

### Assistant (`2026-12-06T10:16:16Z`)

> *Tools invoked: `run_command, read_file`*

### Assistant (`2026-12-06T10:16:24Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-06T10:16:38Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-06T10:18:15Z`)

> *Tools invoked: `read_file`*

### Assistant (`2026-12-06T10:18:19Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-06T10:18:55Z`)

> *Tools invoked: `update_steps, update_focus, edit_file, edit_file`*

### Assistant (`2026-12-06T10:19:25Z`)

> *Tools invoked: `update_steps, update_focus, edit_file, edit_file`*

### Assistant (`2026-12-06T10:20:00Z`)

> *Tools invoked: `read_file`*

### Assistant (`2026-12-06T10:20:05Z`)

> *Tools invoked: `edit_file`*

### Assistant (`2026-12-06T10:20:14Z`)

> *Tools invoked: `update_steps, update_focus, run_command`*

### Assistant (`2026-12-06T10:20:31Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-06T10:20:42Z`)

> *Tools invoked: `update_focus, edit_file, edit_file, edit_file`*

### Assistant (`2026-12-06T10:20:57Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-06T10:21:12Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-06T10:21:23Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-06T10:21:43Z`)

> *Tools invoked: `read_file, read_file, read_file, read_file`*

### Assistant (`2026-12-06T10:21:47Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-06T10:22:00Z`)

> *Tools invoked: `run_command, run_command`*

### Assistant (`2026-12-06T10:22:25Z`)

> *Tools invoked: `read_file`*

### Assistant (`2026-12-06T10:22:31Z`)

> *Tools invoked: `read_file`*

### Assistant (`2026-12-06T10:22:35Z`)

> *Tools invoked: `read_file`*

### Assistant (`2026-12-06T10:22:38Z`)

> *Tools invoked: `read_file`*

### Assistant (`2026-12-06T10:22:43Z`)

> *Tools invoked: `run_command, update_steps, update_focus`*

### Assistant (`2026-12-06T10:22:58Z`)

Implemented **Option 1 (Dual-Field Reporting: Known Totals + `null` for Affected Totals)** so un-retranslated foreign-currency balances with missing closing FX rates are excluded from reported balances and treated as `null` instead of assuming their old carrying value.

### Changes Made

1. **Models ([src/models.py](file:///c:/Users/tanma/AI_products/plainflow/src/models.py))**
   - Added [`UnvaluedFXItem`](file:///c:/Users/tanma/AI_products/plainflow/src/models.py#L240-L258) to track any foreign-currency item excluded due to a missing FX rate.
   - Updated [`ConsolidatedTBRow`](file:///c:/Users/tanma/AI_products/plainflow/src/models.py#L225-L237) to support `balance_gbp: StrictDecimal | None` alongside `known_balance_gbp: StrictDecimal`.
   - Updated [`SgdBankStatus`](file:///c:/Users/tanma/AI_products/plainflow/src/models.py#L272-L281) with optional `excluded_carrying_gbp`, `known_total_assets`, and `known_total_equity`.
   - Updated [`ConsolidationResult`](file:///c:/Users/tanma/AI_products/plainflow/src/models.py#L359-L388) with nullable `total_assets`, `total_liabilities`, `total_equity`, and `translation_reserve_movement` paired with their `known_*` counterparts, `excluded_carrying_gbp`, `excluded_bs_carrying_gbp`, and `unvalued_fx_items`.

2. **Consolidation Engine ([src/consolidate.py](file:///c:/Users/tanma/AI_products/plainflow/src/consolidate.py))**
   - In Step 2 ([src/consolidate.py](file:///c:/Users/tanma/AI_products/plainflow/src/consolidate.py#L554-L639)), when `rate is None`, subtracted `row.signed_amount` (`23010.00` GBP for UK `1210`) from `local_balances[ent_id][target_group]` rather than retaining it.
   - Replaced `FX_CARRYING_AMOUNT_RETAINED` (`action="assumed"`) with `FX_BALANCE_EXCLUDED_AS_NULL` (`action="flagged"`).
   - Updated the balance-sheet cross-check ([src/consolidate.py](file:///c:/Users/tanma/AI_products/plainflow/src/consolidate.py#L1397-L1402)) to verify `(known_total_net_assets + excluded_bs_carrying_gbp) == known_total_equity`, and marked affected accounts/totals (`1100`, `total_assets`, `total_equity`, and foreign-entity `translation_reserve_movement`) as `None` (`null`).

3. **Statement Writers & Self-Checks ([src/statements.py](file:///c:/Users/tanma/AI_products/plainflow/src/statements.py), [src/main.py](file:///c:/Users/tanma/AI_products/plainflow/src/main.py))**
   - [`write_consolidated_tb`](file:///c:/Users/tanma/AI_products/plainflow/src/statements.py#L75-L96) now writes both `balance_gbp` (`"null"` for `1100`) and `known_balance_gbp` (`"7787215.90"` for `1100`).
   - [`write_balance_sheet`](file:///c:/Users/tanma/AI_products/plainflow/src/statements.py#L118-L211) outputs `null` for `1100`, `3200`, `total_assets`, `total_equity`, and `total_liabilities_and_equity`, alongside `known_amount_gbp` / `known_total_*`, `excluded_carrying_gbp`, and `unvalued_fx_items`.
   - [`write_changes_in_equity`](file:///c:/Users/tanma/AI_products/plainflow/src/statements.py#L254-L315) nulls affected closing equity lines while preserving `known_*` fields.
   - [`write_control_figures`](file:///c:/Users/tanma/AI_products/plainflow/src/statements.py#L318-L364) preserves the 12 top-level keys, sets `total_assets` and `total_equity` to `null`, and records `excluded_carrying_gbp`, `known_total_assets`, and `known_total_equity` under `sgd_bank_gbp`.
   - [`run_self_checks`](file:///c:/Users/tanma/AI_products/plainflow/src/main.py#L20-L108) validates the dual-field TB and BS identities and `null` markers.

4. **Tests & Regenerated Outputs**
   - Updated assertions in [tests/test_calculator.py](file:///c:/Users/tanma/AI_products/plainflow/tests/test_calculator.py), [tests/test_reviewer.py](file:///c:/Users/tanma/AI_products/plainflow/tests/test_reviewer.py), and [tests/test_no_hardcoded_data.py](file:///c:/Users/tanma/AI_products/plainflow/tests/test_no_hardcoded_data.py).
   - Regenerated all 7 files in `output/` (preserving the existing LLM journal review verdicts from [output/control_figures.json](file:///c:/Users/tanma/AI_products/plainflow/output/control_figures.json)):
     - [output/consolidated_tb.csv](file:///c:/Users/tanma/AI_products/plainflow/output/consolidated_tb.csv): row `1100` has `balance_gbp = null`, `known_balance_gbp = 7787215.90`.
     - [output/balance_sheet.json](file:///c:/Users/tanma/AI_products/plainflow/output/balance_sheet.json): `total_assets: null`, `known_total_assets: "28552262.95"`, `total_equity: null`, `known_total_equity: "18446143.15"`, `excluded_carrying_gbp: "23010.00"`.
     - [output/control_figures.json](file:///c:/Users/tanma/AI_products/plainflow/output/control_figures.json): `total_assets: null`, `total_equity: null`, `sgd_bank_gbp.value: null`, `sgd_bank_gbp.excluded_carrying_gbp: "23010.00"`.
     - [output/issues.json](file:///c:/Users/tanma/AI_products/plainflow/output/issues.json): logs `FX_BALANCE_EXCLUDED_AS_NULL` (`action="flagged"`) instead of `FX_CARRYING_AMOUNT_RETAINED`.

### Verification
- Ran `.\.venv\Scripts\python.exe -m pytest`: **38 passed** in 5.33s.
- Ran `run_self_checks` against the regenerated `output/` files: all 4 post-consolidation checks passed.
