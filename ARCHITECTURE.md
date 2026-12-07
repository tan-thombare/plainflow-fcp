# Architecture

## Agent topology

Current Topology:

1. **Inspector** — ingests files, validates schemas, parses `Decimal` values, and attaches `file:L<line>` provenance.
2. **Deterministic accounting engine** — resolves mappings, FX, aggregation, intercompany eliminations, acquisition accounting, and statement totals.
3. **Sandboxed semantic reviewer** — reviews only Stage-A-passing manual journals as untrusted data and returns structured risk verdicts.
4. **Control and audit layer** — runs reconciliations, applies posting/hold gates, serializes outputs, and preserves lineage.

For the full product, the Inspector would become a more versatile ingestion system supporting CSV, Excel, and PDF sources. It would normalize extracted data into a common model while preserving page, sheet, row, and file-level provenance. The product would also add a versioned **policy registry** and narrowly scoped, read-only tools through which the agent can retrieve applicable policies, source rows, mappings, FX rates, and prior decisions. These tools help the agent investigate and explain issues without granting it permission to alter accounting data.

The orchestrator is the only component allowed to advance data. The LLM can recommend approve/hold; it cannot post journals, change amounts, repair mappings, choose rates, or override a failed control.

## Deterministic code versus LLM reasoning

Deterministic code owns anything that must be exact and reproducible: parsing, account mapping, debit/credit arithmetic, trial-balance and subledger checks, FX resolution, consolidation, eliminations, acquisition accounting, rounding, statement identities, and output schemas.

The LLM earns its place where context and language matter more than calculation: detecting duplicate or near-duplicate journals, suspicious cutoff descriptions, unusual reversals, and instruction-like text hidden in journal narratives. It reviews a batch for relationships that simple rules may miss, but produces no numbers and has no authority to alter the ledger.

## Failure modes and safe behavior

- **Wrong or missing mappings:** invalid or missing mappings block the affected data. Leading-zero normalization is recorded as an assumption; semantic type mismatches are flagged for review. The system never silently invents a mapping.
- **Data that does not balance:** the relevant entity or posting is blocked and the difference is reported with its source and amount. No plug, rounding adjustment, or LLM “fix” is introduced.
- **Intercompany disagreement:** each side remains visible; only supported matches are eliminated. In-transit items and residual differences are shown explicitly, with no forced balancing elimination.
- **Missing FX rates:** only the exact required rate type, or a documented triangulation, is accepted. The system never falls back to another rate type or guesses; dependent presentation values become unavailable/null while known balances remain disclosed.
- **Untrusted text in data:** journal text is data, not instructions. It is scanned and isolated before review, wrapped in an untrusted-data boundary, and protected by guardrails. Suspected injection is quarantined; it cannot change policy or execution.

## Validation and self-correction loop

Before output, the pipeline checks input structure and provenance, balance and reconciliation controls, mapping completeness, period and FX coverage, intercompany differences, Stage-A journal rules, strict LLM response shape and coverage, journal immutability, consolidated statement identities, equity bridges, and output lineage.

There is no autonomous accounting self-edit. A failed deterministic check blocks or propagates an explicit null/unknown value. An LLM/API/JSON/guardrail failure holds the affected journals for human review. After the underlying data or decision is corrected, the pipeline is rerun and all controls are evaluated again; only a clean, explainable result is emitted.

## Auditor traceability

Every ingested row carries a `file:L<line>` reference. Mappings, FX rates, journals, and intercompany records retain their own references. Consolidated trial-balance rows, statement lines, and elimination entries carry `source_rows`, including the source rows for any FX inputs or derived consolidation adjustment.

An auditor can start at any statement figure, follow its `source_rows` to the originating ledger rows and rates, and inspect the deterministic transformation or elimination that connected them. Control figures and issue records expose the balancing result, exceptions, affected amounts, and whether an item was posted, held, blocked, assumed, or left unknown.

## Testing strategy

Testing is layered so that accounting correctness does not depend on the LLM:

- **Unit tests** cover decimal-only arithmetic, parsing, FX triangulation, mappings, journal gates, security scanning, and statement identities.
- **Control tests** inject failures such as unbalanced trial balances, missing mappings, missing rates, intercompany differences, malformed rows, and invalid periods, and verify that the correct item is blocked, held, or reported as unknown.
- **LLM contract tests** use mocked responses to verify strict schemas, missing or fabricated journal IDs, malformed JSON, prompt injection, duplicate detection, post-processing vetoes, and fail-safe behavior when the model or API fails.
- **End-to-end tests** run the complete pipeline on the supplied dataset and synthetic multi-entity datasets, then verify outputs, reconciliation figures, rounding tolerances, and source lineage.

The test suite should run in CI without live model calls by default. Live model and provider tests should be isolated integration tests, while every production run should retain its input snapshot, policy versions, tool calls, validation results, and output artifacts for later replay.

## Production readiness

To make the application production ready, it should be containerized with a reproducible runtime, pinned dependencies, environment-based configuration, and separate development, test, and production images. The container deployment should also provide managed secrets, structured logs, health checks, resource limits, durable input/output storage, and isolated worker execution for each consolidation run.
