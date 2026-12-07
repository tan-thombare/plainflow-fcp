# 06. Remove Hardcoded Source Values

- **Conversation ID:** `f7155e5c-cfa0-4519-930d-59d576e9f7c4`
- **Messages & Steps:** 112 recorded steps

---

## User (`2026-12-05T15:26:53Z`)

Make sure there are no hardcoded values from the source data in the application

### Assistant (`2026-12-05T15:26:54Z`)

> *Tools invoked: `update_focus, run_command`*

### Assistant (`2026-12-05T15:27:04Z`)

> *Tools invoked: `manage_task, run_command`*

### Assistant (`2026-12-05T15:27:11Z`)

> *Tools invoked: `read_file, read_file, read_file, read_file, read_file, read_file, read_file`*

### Assistant (`2026-12-05T15:27:15Z`)

> *Tools invoked: `read_file, read_file, read_file`*

### Assistant (`2026-12-05T15:27:20Z`)

> *Tools invoked: `read_file, read_file`*

### Assistant (`2026-12-05T15:27:24Z`)

> *Tools invoked: `read_file, read_file, read_file, read_file, read_file, read_file, read_file`*

### Assistant (`2026-12-05T15:27:30Z`)

> *Tools invoked: `read_file, read_file, read_file, read_file, read_file, read_file, read_file, read_file`*

### Assistant (`2026-12-05T15:27:36Z`)

> *Tools invoked: `read_file, read_file, read_file, read_file, read_file, read_file, read_file`*

### Assistant (`2026-12-05T15:27:46Z`)

> *Tools invoked: `read_file, run_command`*

### Assistant (`2026-12-05T15:28:06Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-05T15:28:59Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-05T15:29:06Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-05T15:29:12Z`)

> *Tools invoked: `update_steps, update_focus`*

### Assistant (`2026-12-05T15:29:41Z`)

> *Tools invoked: `edit_file`*

### Assistant (`2026-12-05T15:29:52Z`)

> *Tools invoked: `edit_file`*

### Assistant (`2026-12-05T15:30:35Z`)

> *Tools invoked: `update_steps, update_focus, edit_file`*

### Assistant (`2026-12-05T15:30:49Z`)

> *Tools invoked: `edit_file`*

### Assistant (`2026-12-05T15:31:20Z`)

> *Tools invoked: `update_steps, update_focus, edit_file, edit_file`*

### Assistant (`2026-12-05T15:31:36Z`)

> *Tools invoked: `update_steps, update_focus, write_file`*

### Assistant (`2026-12-05T15:33:01Z`)

> *Tools invoked: `update_steps, update_focus, edit_file, edit_file, edit_file, read_file`*

### Assistant (`2026-12-05T15:33:23Z`)

> *Tools invoked: `edit_file, update_steps, update_focus, run_command`*

### Assistant (`2026-12-05T15:33:39Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-05T15:33:47Z`)

> *Tools invoked: `run_command`*

### Assistant (`2026-12-05T15:33:54Z`)

> *Tools invoked: `edit_file, run_command`*

### Assistant (`2026-12-05T15:34:02Z`)

> *Tools invoked: `read_file, read_file, read_file, read_file`*

### Assistant (`2026-12-05T15:34:09Z`)

> *Tools invoked: `edit_file, write_file`*

### Assistant (`2026-12-05T15:34:36Z`)

> *Tools invoked: `run_command, run_command`*

### Assistant (`2026-12-05T15:34:52Z`)

> *Tools invoked: `update_steps`*

### Assistant (`2026-12-05T15:34:57Z`)

All hardcoded values from the source data have been removed across the application and replaced with data-driven resolution from the ingested files.

### Key Changes
- **Ingestion & Domain Models** ([models.py](file:///c:/Users/tanma/AI_products/plainflow/src/models.py), [ingest.py](file:///c:/Users/tanma/AI_products/plainflow/src/ingest.py)):
  - Added `AcquisitionNote`, `GroupPolicies`, and `ConsolidationMetadata` models.
  - Updated `ingest_all` to iterate dynamically over `entities.csv` (`_make_tb_parser` detects TB column schemas from CSV headers, and `map_<entity>.csv` / `<entity>_pl_monthly.csv` are discovered per entity instead of hardcoding `US`, `UK`, `IN`, currencies, or filenames).
  - Parsed `acquisition_note.md` (`_parse_acquisition_note`) and `group_policies.md` (`_parse_group_policies`) plus `adjustments.json`'s `"period"` field during ingestion.
- **FX & Validation Engine** ([fx.py](file:///c:/Users/tanma/AI_products/plainflow/src/fx.py), [validate.py](file:///c:/Users/tanma/AI_products/plainflow/src/validate.py)):
  - Added `presentation_currency` support (`to_presentation_with_sources`) and `get_rate_object_with_sources` to `FXResolver`.
  - Replaced hardcoded `FY2024_START`, `FY2024_END`, and `PRESENTATION_CURRENCY` with `resolve_consolidation_context(data)`.
  - Replaced hardcoded UK Sage 50 entity checks with `erp_system` checks, resolved subledger receivable/payable group codes dynamically from `group_coa.csv`, and generalized monthly P&L reconciliation (`_check_entity_tb_vs_monthly_pl`) across any entity with monthly P&L rows.
- **Prompts & Journal Triage** ([prompts.py](file:///c:/Users/tanma/AI_products/plainflow/src/prompts.py), [journals.py](file:///c:/Users/tanma/AI_products/plainflow/src/journals.py)):
  - Removed dataset-specific text and journal examples from `SYSTEM_PROMPT` and added `build_system_prompt(...)` parameterized with group and period metadata from `resolve_consolidation_context(data)`.
  - Updated `_run_stage_a_gate` and `triage_journals` to use resolved period boundaries and removed the dataset-specific `"external"` stopword in `_desc_tokens`.
- **Consolidation Engine** ([consolidate.py](file:///c:/Users/tanma/AI_products/plainflow/src/consolidate.py)):
  - Removed `DEFAULT_INDIA_CONSIDERATION_INR` (`690000000`) and `DEFAULT_MAPPING_OVERRIDES` (`("UK", "2310"): "2300"`). Mapping overrides are derived dynamically via `_derive_mapping_overrides` from exact CoA name/statement conflicts, and acquisition consideration is read from `AcquisitionNote` (or computed from investment balance × spot rate).
  - Resolved accounting roles (`_CoARoles`), parent/subsidiary roles, investment account matching (`_match_investment_account_to_subsidiary`), missing FX bank status, intercompany difference breakdown notes, elimination descriptions, and translation reserve components dynamically from the ingested data.
- **Statement Writers & CLI** ([statements.py](file:///c:/Users/tanma/AI_products/plainflow/src/statements.py), [main.py](file:///c:/Users/tanma/AI_products/plainflow/src/main.py), [main.py](file:///c:/Users/tanma/AI_products/plainflow/main.py), [__init__.py](file:///c:/Users/tanma/AI_products/plainflow/src/__init__.py)):
  - Updated `write_balance_sheet`, `write_profit_and_loss`, `write_changes_in_equity`, and `print_summary` / `run_self_checks` to use `ConsolidationResult.metadata` instead of hardcoded group names, dates (`2024-12-31`, `2023-12-31`), period strings (`FY2024`), or `"GBP"`.

### Verification
- Added [test_no_hardcoded_data.py](file:///c:/Users/tanma/AI_products/plainflow/tests/test_no_hardcoded_data.py) verifying that `SYSTEM_PROMPT` contains no source-data specifics and that `run_pipeline(..., use_llm=False)` succeeds end-to-end on a fully synthetic dataset (`Acme Holdings`, `FY2026`, `EUR`/`CHF`/`JPY`/`NOK`, entities `HQ`/`EU`/`JP`, 75% acquisition).
- Ran `uv run pytest -v`: **27 passed** (`tests/test_calculator.py`, `tests/test_inspector.py`, `tests/test_no_hardcoded_data.py`, `tests/test_reviewer.py`).
- Ran `uv run python -m src.main --no-llm --initials tt`: completed with exit code 0 and all 4 post-consolidation self-checks passing.
