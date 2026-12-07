"""Run the deterministic multi-entity consolidation pipeline (Part 1 + Part 2)."""

from __future__ import annotations

from pathlib import Path

from src.consolidate import consolidate, filter_stage_a_approved_journals
from src.ingest import ingest_all
from src.statements import write_all_outputs
from src.validate import run_inspector


def main() -> None:
    """Execute deterministic ingestion, validation, consolidation, and statement output."""
    data_dir = Path("data")
    output_dir = Path("output")

    data, ingest_issues = ingest_all(data_dir)
    issues = [*ingest_issues, *run_inspector(data)]
    approved_journals = filter_stage_a_approved_journals(data, issues)
    result = consolidate(data, approved_journals, issues)
    paths = write_all_outputs(result, output_dir)

    print("Consolidation complete. Generated outputs:")
    for name, path in paths.items():
        print(f"  - {name}: {path}")


if __name__ == "__main__":
    main()
