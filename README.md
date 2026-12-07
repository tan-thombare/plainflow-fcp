# Northwind Group FY2024 Financial Consolidation Pipeline

Deterministic multi-entity financial consolidation (US, UK, India) with full `file:line` provenance, `Decimal`-only monetary arithmetic, and a strict two-stage manual journal review gate (Stage A deterministic hard checks + Stage B sandboxed `gpt-5-mini` semantic review via AWS).

## Architecture

1. **Part 1 — Ingestion & Inspector (`src/models.py`, `src/ingest.py`, `src/validate.py`)**
   - Ingests all CSV/JSON files with `file:L<line>` provenance and strict `Decimal` parsing (floats rejected).
   - Runs deterministic checks: trial balance zero-sum, subledger reconciliation, account mapping validation, India TB vs. monthly P&L, FX rate completeness, intercompany reconciliation, and Stage A journal hard gate (`JE-006`, `JE-016`, `JE-017`).

2. **Part 2 — FX, Consolidation & Statements (`src/fx.py`, `src/consolidate.py`, `src/statements.py`)**
   - Full-precision FX translation and triangulation (closing, average, H2 average, spot) without rate-type fallback.
   - Records in-transit intercompany items (`INV-US-2291`), eliminates IC receivables/payables/fees, computes India mid-year acquisition goodwill & 20% NCI, reconciles equity bridge, and rounds to 2dp (`ROUND_HALF_UP`) only at output serialization.

3. **Part 3 — Sandboxed AI Reviewer & CLI (`src/prompts.py`, `src/journals.py`, `src/main.py`)**
   - **Stage A (Deterministic Gate):** Rejects unbalanced (`JE-006`), out-of-period (`JE-017`), and unmapped-account (`JE-016`) entries before any LLM call; Stage A rejections cannot be overridden.
   - **Stage B (Sandboxed LLM Review):** Wraps only Stage-A-passing journals inside `<UNTRUSTED_JOURNAL_DATA>...</UNTRUSTED_JOURNAL_DATA>`, enforces zero LLM math, parses strict Pydantic v2 verdicts, fails safe on API/JSON errors (holds unreviewed entries instead of silently posting), and flags semantic risks such as duplicate accruals (`JE-019` duplicating `JE-014`).

## Setup

Create a `.env` file in the project root (see `.env.example`):

```env
AWS_API_KEY=your-aws-bedrock-or-gateway-api-key
# Optional overrides:
# AWS_REGION=us-east-1
# AWS_BASE_URL=https://bedrock-mantle.us-east-1.api.aws/openai/v1
# LLM_MODEL=gpt-5-mini
```

Install dependencies with `uv`:

```bash
uv sync
```

## Run the Consolidation Pipeline

Single command to run ingestion, deterministic validation, two-stage journal triage, consolidation, self-checks, and output generation into `./output`:

```bash
uv run python -m src.main
```

Optional flags:
- `--data-dir ./data` — Input dataset directory (default: `./data`)
- `--output-dir ./output` — Output directory for the 7 artifacts (default: `./output`)
- `--initials` — Optional suffix for `control_figures_<initials>.json` (default: none, writes `control_figures.json`)
- `--no-llm` — Skip Stage B LLM call and use deterministic duplicate heuristics (for offline testing)


## Generated Outputs

1. `consolidated_tb.csv`
2. `balance_sheet.json`
3. `profit_and_loss.json`
4. `changes_in_equity.json`
5. `eliminations.csv`
6. `issues.json`
7. `control_figures.json`

## Run Tests

```bash
uv run pytest -v
```
