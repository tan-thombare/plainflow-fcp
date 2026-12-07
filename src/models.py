"""Pydantic v2 domain models for multi-entity deterministic ingestion and validation."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field


def _reject_float(value: object) -> object:
    """Prevent accidental float usage in monetary amounts or FX rates."""
    if isinstance(value, float):
        raise TypeError("float is not allowed for monetary amounts or FX rates; use Decimal or str")
    return value


StrictDecimal = Annotated[Decimal, BeforeValidator(_reject_float)]


class ProvenanceModel(BaseModel):
    """Base model enforcing strict types and provenance tracking."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    source_ref: str = Field(..., description="Origin in 'filename:L<line>' format.")


class Entity(ProvenanceModel):
    """Legal entity metadata from entities.csv."""

    entity_id: str
    legal_name: str
    country: str
    functional_currency: str
    ownership_pct: StrictDecimal | None = None
    acquisition_date: date | None = None
    financial_year_end: str
    erp_system: str
    tb_file: str


class GroupAccount(ProvenanceModel):
    """Group chart of accounts entry from group_coa.csv."""

    account_code: str
    account_name: str
    account_type: str
    statement: str
    cash_flow_category: str
    normal_balance: str


class AccountMapping(ProvenanceModel):
    """Local-to-group account mapping row from map_uk.csv or map_in.csv."""

    entity_id: str
    local_code: str
    local_name: str
    group_code: str


class FXRate(ProvenanceModel):
    """Exchange rate entry from fx_rates.csv."""

    base_currency: str
    quote_currency: str
    rate_type: str
    rate: StrictDecimal
    as_of: str
    convention: str


class PriorYearEquity(ProvenanceModel):
    """Prior-year group equity opening balance from prior_year_group.csv."""

    group_account: str
    account_name: str
    amount_gbp: StrictDecimal
    as_of: date
    note: str | None = None


class SubledgerControl(ProvenanceModel):
    """AR/AP subledger control total from subledger_controls.csv."""

    entity_id: str
    ledger: str
    currency: str
    control_total: StrictDecimal
    as_of: date


class LedgerRow(ProvenanceModel):
    """Canonical normalized trial balance row (Debit positive, Credit negative)."""

    entity_id: str
    local_code: str
    local_name: str
    signed_amount: StrictDecimal
    functional_currency: str
    cost_centre: str | None = None
    txn_currency: str | None = None
    txn_amount: StrictDecimal | None = None


class MonthlyPLRow(ProvenanceModel):
    """Monthly P&L breakdown row from <entity>_pl_monthly.csv."""

    entity_id: str
    ledger_code: str
    ledger_name: str
    month: str
    amount: StrictDecimal
    dr_cr: str
    signed_amount: StrictDecimal


class IntercompanyRow(ProvenanceModel):
    """Intercompany transaction row from intercompany.csv."""

    reporting_entity: str
    counterparty: str
    doc_ref: str
    doc_date: date
    doc_currency: str
    doc_amount: StrictDecimal
    booked_currency: str
    booked_amount: StrictDecimal
    description: str


class JournalLine(BaseModel):
    """Single debit/credit line within a manual adjustment journal entry."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    account: str
    debit: StrictDecimal
    credit: StrictDecimal
    memo: str | None = None
    source_ref: str | None = None


class JournalEntry(ProvenanceModel):
    """Manual journal adjustment entry from adjustments.json."""

    id: str
    entity: str
    date: date
    description: str
    prepared_by: str
    lines: list[JournalLine]


class Issue(BaseModel):
    """Deterministic validation or ingestion defect record."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    code: str
    file: str
    line: int | None = None
    entity: str | None = None
    amount_affected: StrictDecimal | None = None
    currency: str | None = None
    action: Literal["blocked", "assumed", "flagged"]
    message: str


class AcquisitionNote(BaseModel):
    """Parsed acquisition metadata from acquisition_note.md."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    entity_name: str | None = None
    completion_date: date | None = None
    ownership_pct: StrictDecimal | None = None
    consideration_amount: StrictDecimal | None = None
    consideration_currency: str | None = None
    source_ref: str | None = None


class GroupPolicies(BaseModel):
    """Parsed consolidation policy metadata from group_policies.md."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    group_name: str | None = None
    period_label: str | None = None
    period_start: date | None = None
    period_end: date | None = None
    presentation_currency: str | None = None
    fx_gain_loss_account: str | None = None
    translation_reserve_account: str | None = None
    source_ref: str | None = None


class IngestedData(BaseModel):
    """Container holding all parsed datasets with provenance."""

    model_config = ConfigDict(extra="forbid")

    entities: list[Entity]
    group_coa: list[GroupAccount]
    mappings: dict[str, list[AccountMapping]]
    fx_rates: list[FXRate]
    prior_year_equity: list[PriorYearEquity]
    subledger_controls: list[SubledgerControl]
    trial_balances: dict[str, list[LedgerRow]]
    in_pl_monthly: list[MonthlyPLRow]
    intercompany: list[IntercompanyRow]
    adjustments: list[JournalEntry]
    acquisition_note: AcquisitionNote | None = None
    group_policies: GroupPolicies | None = None
    adjustments_period: str | None = None

    @property
    def journals(self) -> list[JournalEntry]:
        """Alias for adjustments to provide a consistent journal collection accessor."""
        return self.adjustments


class ConsolidatedTBRow(BaseModel):
    """Single aggregated group account row in the consolidated trial balance."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    account_code: str
    account_name: str
    account_type: str
    statement: str
    normal_balance: str
    balance_gbp: StrictDecimal | None
    known_balance_gbp: StrictDecimal
    source_rows: list[str]


class UnvaluedFXItem(BaseModel):
    """Foreign-currency balance excluded from consolidated totals due to missing FX rate."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    entity: str
    local_code: str
    local_name: str
    group_account_code: str
    group_account_name: str
    account_type: str
    statement: str
    txn_currency: str
    txn_amount: StrictDecimal
    functional_currency: str
    excluded_carrying_local: StrictDecimal
    excluded_carrying_gbp: StrictDecimal
    value_gbp: StrictDecimal | None = None
    reason: str
    source_rows: list[str]


class EliminationLine(BaseModel):
    """Single debit/credit line of a consolidation elimination or IC adjustment entry."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    entry_id: str
    description: str
    account_code: str
    amount_gbp: StrictDecimal
    source_rows: list[str]


class SgdBankStatus(BaseModel):
    """Explicit null representation when a foreign-currency bank closing FX rate is missing."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    value: StrictDecimal | None = None
    reason: str
    excluded_carrying_gbp: StrictDecimal | None = None
    known_total_assets: StrictDecimal | None = None
    known_total_equity: StrictDecimal | None = None


class IntercompanyDifferenceBreakdown(BaseModel):
    """Breakdown of pre-elimination intercompany differences by root cause."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    in_transit_doc_ref: str
    in_transit_usd: StrictDecimal
    in_transit_gbp: StrictDecimal
    bs_fx_retranslation_gbp: StrictDecimal
    bs_total_difference_gbp: StrictDecimal
    pl_fx_rate_difference_gbp: StrictDecimal
    net_after_elimination_gbp: StrictDecimal
    causes: list[str]


class RejectedJournalInfo(BaseModel):
    """Summary of an unapproved or blocked manual journal entry."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    id: str
    entity: str
    reasons: list[str]


class JournalSummary(BaseModel):
    """Summary of posted, rejected, and held adjustment journals."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    approved_count: int
    approved_ids: list[str]
    rejected_count: int
    rejected: list[RejectedJournalInfo]
    posted: int = 0
    held_for_review: int = 0
    held_for_review_ids: list[str] = Field(default_factory=list)
    held: list[RejectedJournalInfo] = Field(default_factory=list)


class EquityBridge(BaseModel):
    """Full opening-to-closing movement bridge for consolidated equity."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    opening_share_capital: StrictDecimal
    opening_retained_earnings: StrictDecimal
    opening_translation_reserve: StrictDecimal
    opening_nci: StrictDecimal
    profit_owners: StrictDecimal
    profit_nci: StrictDecimal
    translation_reserve_movement: StrictDecimal
    acquisition_nci_spot: StrictDecimal
    nci_translation_reserve_movement: StrictDecimal
    closing_share_capital: StrictDecimal
    closing_retained_earnings: StrictDecimal
    closing_translation_reserve: StrictDecimal
    closing_nci: StrictDecimal
    source_rows: list[str]


class ConsolidationMetadata(BaseModel):
    """Reporting period, currency, and group metadata derived from ingested data."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    group_name: str
    presentation_currency: str
    period_label: str
    period_start: str
    period_end: str
    prior_year_as_of: str
    pl_period_description: str


class ConsolidationResult(BaseModel):
    """Full unrounded deterministic consolidation output at full Decimal precision."""

    model_config = ConfigDict(extra="forbid")

    consolidated_tb: list[ConsolidatedTBRow]
    eliminations: list[EliminationLine]
    equity_bridge: EquityBridge
    group_revenue: StrictDecimal
    group_profit: StrictDecimal
    profit_owners: StrictDecimal
    profit_nci: StrictDecimal
    nci_closing: StrictDecimal
    goodwill_closing: StrictDecimal
    translation_reserve_movement: StrictDecimal | None
    known_translation_reserve_movement: StrictDecimal
    total_assets: StrictDecimal | None
    known_total_assets: StrictDecimal
    total_liabilities: StrictDecimal | None
    known_total_liabilities: StrictDecimal
    total_equity: StrictDecimal | None
    known_total_equity: StrictDecimal
    excluded_carrying_gbp: StrictDecimal = Decimal("0")
    excluded_bs_carrying_gbp: StrictDecimal = Decimal("0")
    unvalued_fx_items: list[UnvaluedFXItem] = Field(default_factory=list)
    intercompany_difference: IntercompanyDifferenceBreakdown
    sgd_bank_gbp: SgdBankStatus
    journals: JournalSummary
    issues: list[Issue]
    metadata: ConsolidationMetadata | None = None
