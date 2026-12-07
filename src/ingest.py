"""Deterministic CSV and JSON ingestion with exact file:line provenance."""

from __future__ import annotations

import csv
import json
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable, TypeVar

from pydantic import ValidationError

from src.models import (
    AccountMapping,
    AcquisitionNote,
    Entity,
    FXRate,
    GroupAccount,
    GroupPolicies,
    IngestedData,
    IntercompanyRow,
    Issue,
    JournalEntry,
    JournalLine,
    LedgerRow,
    MonthlyPLRow,
    PriorYearEquity,
    SubledgerControl,
)

T = TypeVar("T")


def _clean_str(value: str | None) -> str | None:
    """Strip whitespace and convert empty strings to None."""
    if value is None:
        return None
    stripped = value.strip()
    return stripped if stripped != "" else None


def _require_str(row: dict[str, str | None], field: str) -> str:
    """Extract a required non-empty string field from a CSV row."""
    val = _clean_str(row.get(field))
    if val is None:
        raise ValueError(f"Missing required field '{field}'")
    return val


def _parse_decimal(value: str | None, field: str) -> Decimal:
    """Parse a finite Decimal from a string without using float."""
    cleaned = _clean_str(value)
    if cleaned is None:
        raise ValueError(f"Missing required numeric field '{field}'")
    try:
        dec = Decimal(cleaned)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid decimal value '{cleaned}' for '{field}'") from exc
    if not dec.is_finite():
        raise ValueError(f"Non-finite decimal value '{cleaned}' for '{field}'")
    return dec


def _parse_optional_decimal(value: str | None, field: str) -> Decimal | None:
    """Parse an optional finite Decimal from a string."""
    cleaned = _clean_str(value)
    if cleaned is None:
        return None
    return _parse_decimal(cleaned, field)


def _read_csv_rows(
    path: Path,
    parser: Callable[[dict[str, str | None], str], T] | Callable[[list[str]], Callable[[dict[str, str | None], str], T]],
    issues: list[Issue],
    entity_id: str | None = None,
    *,
    parser_from_headers: bool = False,
) -> list[T]:
    """Read a CSV file via csv.DictReader, recording file:line provenance and logging malformed rows."""
    if not path.exists():
        issues.append(
            Issue(
                code="MISSING_FILE",
                file=path.name,
                line=None,
                entity=entity_id,
                amount_affected=None,
                currency=None,
                action="blocked",
                message=f"Required input file '{path.name}' was not found in {path.parent}.",
            )
        )
        return []

    records: list[T] = []
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            issues.append(
                Issue(
                    code="MALFORMED_FILE",
                    file=path.name,
                    line=1,
                    entity=entity_id,
                    amount_affected=None,
                    currency=None,
                    action="blocked",
                    message=f"CSV file '{path.name}' is empty or missing a header row.",
                )
            )
            return []

        reader.fieldnames = [name.strip() for name in reader.fieldnames]
        row_parser: Callable[[dict[str, str | None], str], T] = (
            parser(reader.fieldnames)  # type: ignore[arg-type,assignment]
            if parser_from_headers
            else parser  # type: ignore[assignment]
        )
        for raw_row in reader:
            line_num = reader.line_num
            source_ref = f"{path.name}:L{line_num}"
            normalized_row: dict[str, str | None] = {
                (k.strip() if k is not None else ""): _clean_str(v)
                for k, v in raw_row.items()
                if k is not None
            }
            try:
                records.append(row_parser(normalized_row, source_ref))
            except (ValidationError, ValueError, TypeError, KeyError) as exc:
                issues.append(
                    Issue(
                        code="MALFORMED_ROW",
                        file=path.name,
                        line=line_num,
                        entity=entity_id or normalized_row.get("entity_id"),
                        amount_affected=None,
                        currency=None,
                        action="blocked",
                        message=f"Malformed row at {source_ref}: {exc}",
                    )
                )
    return records


def _parse_entity(row: dict[str, str | None], source_ref: str) -> Entity:
    return Entity(
        entity_id=_require_str(row, "entity_id"),
        legal_name=_require_str(row, "legal_name"),
        country=_require_str(row, "country"),
        functional_currency=_require_str(row, "functional_currency"),
        ownership_pct=_parse_optional_decimal(row.get("ownership_pct"), "ownership_pct"),
        acquisition_date=row.get("acquisition_date"),  # type: ignore[arg-type]
        financial_year_end=_require_str(row, "financial_year_end"),
        erp_system=_require_str(row, "erp_system"),
        tb_file=_require_str(row, "tb_file"),
        source_ref=source_ref,
    )


def _parse_group_account(row: dict[str, str | None], source_ref: str) -> GroupAccount:
    return GroupAccount(
        account_code=_require_str(row, "account_code"),
        account_name=_require_str(row, "account_name"),
        account_type=_require_str(row, "account_type"),
        statement=_require_str(row, "statement"),
        cash_flow_category=_require_str(row, "cash_flow_category"),
        normal_balance=_require_str(row, "normal_balance"),
        source_ref=source_ref,
    )


def _make_mapping_parser(entity_id: str) -> Callable[[dict[str, str | None], str], AccountMapping]:
    def _parse(row: dict[str, str | None], source_ref: str) -> AccountMapping:
        return AccountMapping(
            entity_id=entity_id,
            local_code=_require_str(row, "local_code"),
            local_name=_require_str(row, "local_name"),
            group_code=_require_str(row, "group_code"),
            source_ref=source_ref,
        )

    return _parse


def _parse_fx_rate(row: dict[str, str | None], source_ref: str) -> FXRate:
    return FXRate(
        base_currency=_require_str(row, "base_currency"),
        quote_currency=_require_str(row, "quote_currency"),
        rate_type=_require_str(row, "rate_type"),
        rate=_parse_decimal(row.get("rate"), "rate"),
        as_of=_require_str(row, "as_of"),
        convention=_require_str(row, "convention"),
        source_ref=source_ref,
    )


def _parse_prior_year_equity(row: dict[str, str | None], source_ref: str) -> PriorYearEquity:
    amt_field = next((k for k in row if k == "amount_gbp" or k.startswith("amount_")), "amount_gbp")
    return PriorYearEquity(
        group_account=_require_str(row, "group_account"),
        account_name=_require_str(row, "account_name"),
        amount_gbp=_parse_decimal(row.get(amt_field), amt_field),
        as_of=_require_str(row, "as_of"),  # type: ignore[arg-type]
        note=row.get("note"),
        source_ref=source_ref,
    )


def _parse_subledger_control(row: dict[str, str | None], source_ref: str) -> SubledgerControl:
    return SubledgerControl(
        entity_id=_require_str(row, "entity_id"),
        ledger=_require_str(row, "ledger"),
        currency=_require_str(row, "currency"),
        control_total=_parse_decimal(row.get("control_total"), "control_total"),
        as_of=_require_str(row, "as_of"),  # type: ignore[arg-type]
        source_ref=source_ref,
    )


def _make_tb_parser(
    entity_id: str,
    currency: str,
) -> Callable[[list[str]], Callable[[dict[str, str | None], str], LedgerRow]]:
    """Build a header-driven trial balance parser supporting debit/credit, signed balance, and Dr/Cr schemas."""

    def _from_headers(fieldnames: list[str]) -> Callable[[dict[str, str | None], str], LedgerRow]:
        cols = set(fieldnames)
        if {"debit", "credit"} <= cols:
            def _parse_dr_cr_cols(row: dict[str, str | None], source_ref: str) -> LedgerRow:
                debit = _parse_decimal(row.get("debit"), "debit")
                credit = _parse_decimal(row.get("credit"), "credit")
                return LedgerRow(
                    entity_id=entity_id,
                    local_code=_require_str(row, "account_code"),
                    local_name=_require_str(row, "account_name"),
                    signed_amount=debit - credit,
                    functional_currency=currency,
                    cost_centre=row.get("cost_centre"),
                    txn_currency=row.get("txn_currency"),
                    txn_amount=_parse_optional_decimal(row.get("txn_amount"), "txn_amount"),
                    source_ref=source_ref,
                )

            return _parse_dr_cr_cols

        if "balance" in cols:
            code_col = "nominal_code" if "nominal_code" in cols else "account_code"
            name_col = "description" if "description" in cols else "account_name"

            def _parse_signed_balance(row: dict[str, str | None], source_ref: str) -> LedgerRow:
                return LedgerRow(
                    entity_id=entity_id,
                    local_code=_require_str(row, code_col),
                    local_name=_require_str(row, name_col),
                    signed_amount=_parse_decimal(row.get("balance"), "balance"),
                    functional_currency=currency,
                    cost_centre=row.get("cost_centre"),
                    txn_currency=row.get("txn_currency"),
                    txn_amount=_parse_optional_decimal(row.get("txn_amount"), "txn_amount"),
                    source_ref=source_ref,
                )

            return _parse_signed_balance

        if {"amount", "dr_cr"} <= cols:
            code_col = "ledger_code" if "ledger_code" in cols else "account_code"
            name_col = "ledger_name" if "ledger_name" in cols else "account_name"

            def _parse_amount_drcr(row: dict[str, str | None], source_ref: str) -> LedgerRow:
                amount = _parse_decimal(row.get("amount"), "amount")
                dr_cr = _require_str(row, "dr_cr")
                if dr_cr == "Dr":
                    signed_amount = amount
                elif dr_cr == "Cr":
                    signed_amount = -amount
                else:
                    raise ValueError(f"Expected 'Dr' or 'Cr' for dr_cr, got '{dr_cr}'")

                return LedgerRow(
                    entity_id=entity_id,
                    local_code=_require_str(row, code_col),
                    local_name=_require_str(row, name_col),
                    signed_amount=signed_amount,
                    functional_currency=currency,
                    cost_centre=row.get("cost_centre"),
                    txn_currency=row.get("txn_currency"),
                    txn_amount=_parse_optional_decimal(row.get("txn_amount"), "txn_amount"),
                    source_ref=source_ref,
                )

            return _parse_amount_drcr

        raise ValueError(f"Unrecognized trial balance columns: {sorted(cols)}")

    return _from_headers


def _make_monthly_pl_parser(entity_id: str) -> Callable[[dict[str, str | None], str], MonthlyPLRow]:
    def _parse_monthly_pl(row: dict[str, str | None], source_ref: str) -> MonthlyPLRow:
        amount = _parse_decimal(row.get("amount"), "amount")
        dr_cr = _require_str(row, "dr_cr")
        if dr_cr == "Dr":
            signed_amount = amount
        elif dr_cr == "Cr":
            signed_amount = -amount
        else:
            raise ValueError(f"Expected 'Dr' or 'Cr' for dr_cr, got '{dr_cr}'")

        return MonthlyPLRow(
            entity_id=entity_id,
            ledger_code=_require_str(row, "ledger_code"),
            ledger_name=_require_str(row, "ledger_name"),
            month=_require_str(row, "month"),
            amount=amount,
            dr_cr=dr_cr,
            signed_amount=signed_amount,
            source_ref=source_ref,
        )

    return _parse_monthly_pl


def _parse_intercompany(row: dict[str, str | None], source_ref: str) -> IntercompanyRow:
    return IntercompanyRow(
        reporting_entity=_require_str(row, "reporting_entity"),
        counterparty=_require_str(row, "counterparty"),
        doc_ref=_require_str(row, "doc_ref"),
        doc_date=_require_str(row, "doc_date"),  # type: ignore[arg-type]
        doc_currency=_require_str(row, "doc_currency"),
        doc_amount=_parse_decimal(row.get("doc_amount"), "doc_amount"),
        booked_currency=_require_str(row, "booked_currency"),
        booked_amount=_parse_decimal(row.get("booked_amount"), "booked_amount"),
        description=_require_str(row, "description"),
        source_ref=source_ref,
    )


def _find_line_number(raw_lines: list[str], pattern: re.Pattern[str], start_idx: int, end_idx: int | None = None) -> int | None:
    """Return 1-based line number of the first line matching pattern within [start_idx, end_idx)."""
    stop = len(raw_lines) if end_idx is None else min(end_idx, len(raw_lines))
    for idx in range(start_idx, stop):
        if pattern.search(raw_lines[idx]):
            return idx + 1
    return None


def _read_adjustments(path: Path, issues: list[Issue]) -> tuple[list[JournalEntry], str | None]:
    """Parse adjustments.json and locate exact 1-based line numbers for each entry's 'id'."""
    if not path.exists():
        issues.append(
            Issue(
                code="MISSING_FILE",
                file=path.name,
                line=None,
                entity=None,
                amount_affected=None,
                currency=None,
                action="blocked",
                message=f"Required input file '{path.name}' was not found in {path.parent}.",
            )
        )
        return [], None

    raw_text = path.read_text(encoding="utf-8-sig")
    raw_lines = raw_text.splitlines()
    try:
        payload = json.loads(raw_text, parse_float=Decimal)
    except json.JSONDecodeError as exc:
        issues.append(
            Issue(
                code="MALFORMED_FILE",
                file=path.name,
                line=exc.lineno,
                entity=None,
                amount_affected=None,
                currency=None,
                action="blocked",
                message=f"Invalid JSON in {path.name}: {exc.msg}",
            )
        )
        return [], None

    period_label = _clean_str(payload.get("period")) if isinstance(payload.get("period"), str) else None
    raw_entries = payload.get("entries")
    if not isinstance(raw_entries, list):
        issues.append(
            Issue(
                code="MALFORMED_FILE",
                file=path.name,
                line=1,
                entity=None,
                amount_affected=None,
                currency=None,
                action="blocked",
                message=f"Expected 'entries' array in {path.name}.",
            )
        )
        return [], period_label

    # Pre-locate each entry's 1-based "id" line sequentially in the raw JSON text.
    entry_lines: list[int | None] = []
    search_idx = 0
    for raw_entry in raw_entries:
        if isinstance(raw_entry, dict) and isinstance(raw_entry.get("id"), str):
            entry_id = raw_entry["id"]
            id_pat = re.compile(rf'"id"\s*:\s*"{re.escape(entry_id)}"')
            found_line = _find_line_number(raw_lines, id_pat, search_idx)
            entry_lines.append(found_line)
            if found_line is not None:
                search_idx = found_line
        else:
            entry_lines.append(None)

    entries: list[JournalEntry] = []
    for idx, raw_entry in enumerate(raw_entries):
        entry_line = entry_lines[idx]
        next_entry_line = next((ln for ln in entry_lines[idx + 1 :] if ln is not None), None)
        span_start = (entry_line - 1) if entry_line is not None else 0
        span_end = (next_entry_line - 1) if next_entry_line is not None else len(raw_lines)

        if not isinstance(raw_entry, dict):
            issues.append(
                Issue(
                    code="MALFORMED_ROW",
                    file=path.name,
                    line=entry_line,
                    entity=None,
                    amount_affected=None,
                    currency=None,
                    action="blocked",
                    message=f"Journal entry at index {idx} is not a JSON object.",
                )
            )
            continue

        entry_id = str(raw_entry.get("id", f"index-{idx}"))
        source_ref = f"{path.name}:L{entry_line}" if entry_line is not None else f"{path.name}:L1"
        try:
            raw_lines_list = raw_entry.get("lines")
            if not isinstance(raw_lines_list, list):
                raise ValueError("Missing or invalid 'lines' array")

            parsed_lines: list[JournalLine] = []
            line_search_idx = span_start
            for raw_line in raw_lines_list:
                if not isinstance(raw_line, dict):
                    raise ValueError("Journal line must be a JSON object")
                acct_val = str(raw_line.get("account", "")).strip()
                acct_pat = re.compile(rf'"account"\s*:\s*"{re.escape(acct_val)}"')
                acct_line_num = _find_line_number(raw_lines, acct_pat, line_search_idx, span_end)
                if acct_line_num is not None:
                    line_search_idx = acct_line_num
                debit_raw = raw_line.get("debit")
                credit_raw = raw_line.get("credit")
                debit_val = _parse_decimal(str(debit_raw) if debit_raw is not None else None, "debit")
                credit_val = _parse_decimal(str(credit_raw) if credit_raw is not None else None, "credit")
                memo_raw = raw_line.get("memo")
                memo_val = _clean_str(str(memo_raw)) if memo_raw is not None else None
                parsed_lines.append(
                    JournalLine(
                        account=acct_val,
                        debit=debit_val,
                        credit=credit_val,
                        memo=memo_val,
                        source_ref=f"{path.name}:L{acct_line_num}" if acct_line_num is not None else source_ref,
                    )
                )

            entry = JournalEntry(
                id=_require_str({"id": raw_entry.get("id")}, "id"),
                entity=_require_str({"entity": raw_entry.get("entity")}, "entity"),
                date=raw_entry["date"],
                description=_require_str({"description": raw_entry.get("description")}, "description"),
                prepared_by=_require_str({"prepared_by": raw_entry.get("prepared_by")}, "prepared_by"),
                lines=parsed_lines,
                source_ref=source_ref,
            )
            entries.append(entry)
        except (ValidationError, ValueError, TypeError, KeyError) as exc:
            issues.append(
                Issue(
                    code="MALFORMED_ROW",
                    file=path.name,
                    line=entry_line,
                    entity=raw_entry.get("entity") if isinstance(raw_entry.get("entity"), str) else None,
                    amount_affected=None,
                    currency=None,
                    action="blocked",
                    message=f"Malformed journal entry '{entry_id}' at {source_ref}: {exc}",
                )
            )
    return entries, period_label


def _parse_flexible_date(raw: str) -> date | None:
    """Parse common ISO or natural-language dates (e.g. '2024-07-01' or '1 July 2024')."""
    text = raw.strip()
    for fmt in ("%Y-%m-%d", "%d %B %Y", "%d %b %Y", "%B %d, %Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _parse_acquisition_note(path: Path) -> AcquisitionNote | None:
    """Parse acquisition metadata from acquisition_note.md when present."""
    if not path.exists():
        return None
    text = path.read_text(encoding="utf-8-sig")
    lines = text.splitlines()

    entity_name: str | None = None
    completion_date: date | None = None
    ownership_pct: Decimal | None = None
    consideration_currency: str | None = None
    consideration_amount: Decimal | None = None
    consideration_line: int | None = None

    for idx, line in enumerate(lines, start=1):
        stripped = line.strip()
        if stripped.startswith("# ") and entity_name is None:
            heading = stripped[2:].strip()
            acq_match = re.match(r"Acquisition\s+of\s+(.+)", heading, re.IGNORECASE)
            entity_name = acq_match.group(1).strip() if acq_match else heading

        date_match = re.search(r"\*\*Completion\s+date:\*\*\s*([^,\n]+)", stripped, re.IGNORECASE)
        if date_match and completion_date is None:
            completion_date = _parse_flexible_date(date_match.group(1))

        pct_match = re.search(r"\*\*Interest\s+acquired:\*\*\s*([0-9]+(?:\.[0-9]+)?)\s*%", stripped, re.IGNORECASE)
        if pct_match and ownership_pct is None:
            ownership_pct = Decimal(pct_match.group(1))

        cons_match = re.search(
            r"\*\*Consideration:\*\*\s*([A-Z]{3})\s+([0-9][0-9,]*(?:\.[0-9]+)?)",
            stripped,
            re.IGNORECASE,
        )
        if cons_match and consideration_amount is None:
            consideration_currency = cons_match.group(1).upper()
            consideration_amount = Decimal(cons_match.group(2).replace(",", ""))
            consideration_line = idx

    source_ref = f"{path.name}:L{consideration_line}" if consideration_line is not None else f"{path.name}:L1"
    return AcquisitionNote(
        entity_name=entity_name,
        completion_date=completion_date,
        ownership_pct=ownership_pct,
        consideration_amount=consideration_amount,
        consideration_currency=consideration_currency,
        source_ref=source_ref,
    )


def _parse_group_policies(path: Path) -> GroupPolicies | None:
    """Parse group-level consolidation policies from group_policies.md when present."""
    if not path.exists():
        return None
    text = path.read_text(encoding="utf-8-sig")
    lines = text.splitlines()

    group_name: str | None = None
    period_label: str | None = None
    period_end: date | None = None
    presentation_currency: str | None = None
    translation_reserve_account: str | None = None
    fx_gain_loss_account: str | None = None

    if lines and lines[0].lstrip().startswith("#"):
        heading = lines[0].lstrip("#").strip()
        period_match = re.search(r"\(([^)]+)\)\s*$", heading)
        if period_match:
            period_label = period_match.group(1).strip()
        name_part = re.split(r"\s+-\s+accounting\s+policies", heading, maxsplit=1, flags=re.IGNORECASE)[0].strip()
        if name_part:
            group_name = name_part

    ccy_match = re.search(r"consolidated\s+statements\s+in\s+([A-Z]{3})\b", text, re.IGNORECASE)
    if ccy_match:
        presentation_currency = ccy_match.group(1).upper()

    close_match = re.search(r"closing\s+rate\s+at\s+([0-9]{1,2}\s+[A-Za-z]+\s+[0-9]{4}|[0-9]{4}-[0-9]{2}-[0-9]{2})", text, re.IGNORECASE)
    if close_match:
        period_end = _parse_flexible_date(close_match.group(1))

    tr_match = re.search(r"translation\s+reserve\s*\(\s*account\s+([A-Za-z0-9_-]+)\s*\)", text, re.IGNORECASE)
    if tr_match:
        translation_reserve_account = tr_match.group(1)

    fx_match = re.search(r"(?:group\s+)?account\s+([A-Za-z0-9_-]+)", text[text.lower().find("foreign currency items"):] if "foreign currency items" in text.lower() else "", re.IGNORECASE)
    if fx_match:
        fx_gain_loss_account = fx_match.group(1)

    period_start: date | None = None
    if period_end is not None:
        try:
            period_start = date(period_end.year, 1, 1)
        except ValueError:
            period_start = None

    return GroupPolicies(
        group_name=group_name,
        period_label=period_label,
        period_start=period_start,
        period_end=period_end,
        presentation_currency=presentation_currency,
        fx_gain_loss_account=fx_gain_loss_account,
        translation_reserve_account=translation_reserve_account,
        source_ref=f"{path.name}:L1",
    )


def ingest_all(data_dir: Path) -> tuple[IngestedData, list[Issue]]:
    """Ingest all raw consolidation datasets deterministically with file:line provenance."""
    issues: list[Issue] = []

    entities = _read_csv_rows(data_dir / "entities.csv", _parse_entity, issues)
    group_coa = _read_csv_rows(data_dir / "group_coa.csv", _parse_group_account, issues)

    mappings: dict[str, list[AccountMapping]] = {}
    trial_balances: dict[str, list[LedgerRow]] = {}
    monthly_pl_rows: list[MonthlyPLRow] = []

    for entity in entities:
        ent_id = entity.entity_id
        map_path = data_dir / f"map_{ent_id.lower()}.csv"
        if map_path.exists():
            mappings[ent_id] = _read_csv_rows(
                map_path,
                _make_mapping_parser(ent_id),
                issues,
                entity_id=ent_id,
            )

        tb_path = data_dir / entity.tb_file
        trial_balances[ent_id] = _read_csv_rows(
            tb_path,
            _make_tb_parser(ent_id, entity.functional_currency),
            issues,
            entity_id=ent_id,
            parser_from_headers=True,
        )

        monthly_path = data_dir / f"{ent_id.lower()}_pl_monthly.csv"
        if monthly_path.exists():
            monthly_pl_rows.extend(
                _read_csv_rows(
                    monthly_path,
                    _make_monthly_pl_parser(ent_id),
                    issues,
                    entity_id=ent_id,
                )
            )

    fx_rates = _read_csv_rows(data_dir / "fx_rates.csv", _parse_fx_rate, issues)
    prior_year_equity = _read_csv_rows(data_dir / "prior_year_group.csv", _parse_prior_year_equity, issues)
    subledger_controls = _read_csv_rows(data_dir / "subledger_controls.csv", _parse_subledger_control, issues)

    intercompany = _read_csv_rows(data_dir / "intercompany.csv", _parse_intercompany, issues)
    adjustments, adjustments_period = _read_adjustments(data_dir / "adjustments.json", issues)
    acquisition_note = _parse_acquisition_note(data_dir / "acquisition_note.md")
    group_policies = _parse_group_policies(data_dir / "group_policies.md")

    ingested = IngestedData(
        entities=entities,
        group_coa=group_coa,
        mappings=mappings,
        fx_rates=fx_rates,
        prior_year_equity=prior_year_equity,
        subledger_controls=subledger_controls,
        trial_balances=trial_balances,
        in_pl_monthly=monthly_pl_rows,
        intercompany=intercompany,
        adjustments=adjustments,
        acquisition_note=acquisition_note,
        group_policies=group_policies,
        adjustments_period=adjustments_period,
    )
    return ingested, issues
