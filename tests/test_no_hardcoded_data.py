"""Verify the entire pipeline runs with zero hardcoded values from ./data/ on a synthetic dataset."""

from __future__ import annotations

import json
import shutil
import uuid
from collections.abc import Iterator
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

import pytest

from src.main import run_pipeline
from src.prompts import SYSTEM_PROMPT, build_journal_review_messages
from src.ingest import ingest_all

ROOT_DIR = Path(__file__).resolve().parent.parent


@pytest.fixture()
def synthetic_data_dir() -> Iterator[Path]:
    """Create a completely synthetic multi-entity dataset with different entities, currencies, period, and CoA."""
    tmp = ROOT_DIR / f".tmp_synth_data_{uuid.uuid4().hex[:8]}"
    tmp.mkdir(parents=True, exist_ok=True)
    try:
        (tmp / "group_policies.md").write_text(
            """# Acme Holdings - accounting policies for consolidation (FY2026)

1. **Presentation currency.** The group presents its consolidated statements in EUR.
2. **Translation of entity statements into EUR.**
   - Assets and liabilities: closing rate at 31 December 2026.
   - Exchange differences on translation go to the translation reserve (account 3300).
3. **Foreign currency items inside an entity's own books.** Differences go to profit or loss (group account 7300).
""",
            encoding="utf-8",
        )
        (tmp / "acquisition_note.md").write_text(
            """# Acquisition of Acme Japan KK

- **Completion date:** 1 July 2026
- **Interest acquired:** 75% of the equity share capital
- **Consideration:** JPY 200,000,000, paid in cash on completion by Acme HQ.
""",
            encoding="utf-8",
        )
        (tmp / "entities.csv").write_text(
            """entity_id,legal_name,country,functional_currency,ownership_pct,acquisition_date,financial_year_end,erp_system,tb_file
HQ,Acme HQ AG,Switzerland,CHF,,,31-Dec,NetSuite,tb_hq.csv
EU,Acme Europe GmbH,Germany,EUR,100,2018-01-01,31-Dec,Sage 50,tb_eu.csv
JP,Acme Japan KK,Japan,JPY,75,2026-07-01,31-Mar,Tally,tb_jp.csv
""",
            encoding="utf-8",
        )
        (tmp / "group_coa.csv").write_text(
            """account_code,account_name,account_type,statement,cash_flow_category,normal_balance
1100,Cash and cash equivalents,Asset,BS,Cash,Debit
1200,Trade receivables,Asset,BS,Operating,Debit
1250,Intercompany receivables,Asset,BS,Operating,Debit
1600,Investments in subsidiaries,Asset,BS,Investing,Debit
1610,Investments in subsidiaries - Japan,Asset,BS,Investing,Debit
1700,Goodwill,Asset,BS,NonCash,Debit
2100,Trade payables,Liability,BS,Operating,Credit
2150,Intercompany payables,Liability,BS,Operating,Credit
2300,Deferred income,Liability,BS,Operating,Credit
3100,Share capital,Equity,BS,Financing,Credit
3200,Retained earnings,Equity,BS,NonCash,Credit
3300,Translation reserve,Equity,BS,NonCash,Credit
3400,Non-controlling interest,Equity,BS,NonCash,Credit
4100,Revenue,Revenue,PL,Operating,Credit
4200,Intercompany management fee income,Revenue,PL,Operating,Credit
5100,Cost of sales,Expense,PL,Operating,Debit
6300,Intercompany management fees,Expense,PL,Operating,Debit
7300,Foreign exchange gains and losses,Expense,PL,NonCash,Debit
""",
            encoding="utf-8",
        )
        (tmp / "map_eu.csv").write_text(
            """local_code,local_name,group_code
1200,Bank EUR,1100
1210,Bank NOK,1100
1100,Debtors,1200
2100,Creditors,2100
2150,Due to HQ,2150
2310,Deferred income,4100
3000,Share capital,3100
3200,Retained earnings,3200
4000,Sales,4100
5000,Cost of sales,5100
8210,Management fees HQ,6300
7920,FX differences,7300
""",
            encoding="utf-8",
        )
        (tmp / "map_jp.csv").write_text(
            """local_code,local_name,group_code
JP-CASH,Bank JPY,1100
JP-AR,Receivables,1200
JP-AP,Payables,2100
JP-SC,Share capital,3100
JP-RE,Opening reserves,3200
JP-REV,Sales revenue,4100
JP-COGS,Direct costs,5100
""",
            encoding="utf-8",
        )
        (tmp / "fx_rates.csv").write_text(
            """base_currency,quote_currency,rate_type,rate,as_of,convention
EUR,CHF,opening,0.9500,2025-12-31,CHF per 1 EUR
EUR,CHF,average,0.9600,FY2026,CHF per 1 EUR
EUR,CHF,h2_average,0.9700,2026-07-01 to 2026-12-31,CHF per 1 EUR
EUR,CHF,spot,0.9550,2026-07-01,CHF per 1 EUR
EUR,CHF,closing,0.9400,2026-12-31,CHF per 1 EUR
CHF,JPY,opening,160.00,2025-12-31,JPY per 1 CHF
CHF,JPY,average,162.00,FY2026,JPY per 1 CHF
CHF,JPY,h2_average,165.00,2026-07-01 to 2026-12-31,JPY per 1 CHF
CHF,JPY,spot,160.00,2026-07-01,JPY per 1 CHF
CHF,JPY,closing,168.00,2026-12-31,JPY per 1 CHF
""",
            encoding="utf-8",
        )
        # HQ opening net assets excl 1600 (1000000 - 470000 = 530000 CHF) at 0.95 opening = 557894.736842...
        # EU opening equity = 250000 EUR. Total opening owners equity = 807894.74 EUR.
        (tmp / "prior_year_group.csv").write_text(
            """group_account,account_name,amount_eur,as_of,note
3100,Share capital,500000.00,2025-12-31,Parent share capital
3200,Retained earnings,287894.74,2025-12-31,Opening retained earnings
3300,Translation reserve,20000.00,2025-12-31,Opening FX reserve
3400,Non-controlling interest,0.00,2025-12-31,No NCI
""",
            encoding="utf-8",
        )
        (tmp / "subledger_controls.csv").write_text(
            """entity_id,ledger,currency,control_total,as_of
HQ,Accounts receivable (trade),CHF,300000.00,2026-12-31
HQ,Accounts payable (trade),CHF,150000.00,2026-12-31
EU,Accounts receivable (trade),EUR,200000.00,2026-12-31
EU,Accounts payable (trade),EUR,100000.00,2026-12-31
JP,Accounts receivable (trade),JPY,40000000.00,2026-12-31
JP,Accounts payable (trade),JPY,20000000.00,2026-12-31
""",
            encoding="utf-8",
        )
        # HQ TB (CHF): 1600 = 470,000 CHF, 1610 = 200M/160 = 1,250,000 CHF
        # 1250 IC Rec = 100,000 CHF; 4200 IC Rev = 96,000 CHF
        # Assets: 1100=500000, 1200=300000, 1250=100000, 1600=470000, 1610=1250000 -> total 2,620,000
        # Liab: 2100=-150000; Eq: 3100=-500000, 3200=-500000; Rev: 4100=-2000000, 4200=-96000; Exp: 5100=626000
        # Check sum: 2,620,000 - 150,000 - 1,000,000 - 2,096,000 + 626,000 = 0!
        (tmp / "tb_hq.csv").write_text(
            """account_code,account_name,debit,credit
1100,Cash and cash equivalents,500000.00,0.00
1200,Trade receivables,300000.00,0.00
1250,Intercompany receivable - EU,100000.00,0.00
1600,Investment in EU,470000.00,0.00
1610,Investment in Japan,1250000.00,0.00
2100,Trade payables,0.00,150000.00
3100,Share capital,0.00,500000.00
3200,Retained earnings,0.00,500000.00
4100,Revenue,0.00,2000000.00
4200,IC Management fee income,0.00,96000.00
5100,Cost of sales,626000.00,0.00
""",
            encoding="utf-8",
        )
        # EU TB (EUR): 1210 NOK bank missing closing rate; 2150 IC payable in CHF = -94000 CHF (booked -95000 EUR),
        # in-transit CHF 6000 -> total 100,000 CHF!
        # Assets: 1200=200000, 1210=10000 (50000 NOK), 1100=200000 -> 410,000
        # Liab: 2100=-100000, 2150=-95000, 2310=-30000 -> -225,000
        # Eq: 3000=-250000, 3200=-100000 -> -350,000
        # PL: 4000=-800000, 5000=871000, 8210=94000 -> +165,000
        # Sum: 410,000 - 225,000 - 350,000 + 165,000 = 0!
        (tmp / "tb_eu.csv").write_text(
            """nominal_code,description,cost_centre,txn_currency,txn_amount,balance
1200,Bank EUR,,EUR,,200000.00
1210,Bank NOK,,NOK,50000.00,10000.00
1100,Debtors,,EUR,,200000.00
2100,Creditors,,EUR,,-100000.00
2150,Due to HQ,,CHF,-94000.00,-95000.00
2310,Deferred income,,EUR,,-30000.00
3000,Share capital,,EUR,,-250000.00
3200,Retained earnings,,EUR,,-100000.00
4000,Sales,,EUR,,-800000.00
5000,Cost of sales,,EUR,,871000.00
8210,Management fees HQ,,EUR,,94000.00
""",
            encoding="utf-8",
        )
        # JP TB (JPY): SC=100M, RE=80M, Pre-acq H1 profit=20M -> Net assets at acq = 200M!
        # 75% * 200M = 150M; Consideration = 200M -> Goodwill = 50M JPY; NCI at acq = 50M JPY.
        # H2 profit = 40M JPY (Rev 100M, COGS 60M). Total YTD profit = 60M (Rev 150M, COGS 90M).
        # Assets: Cash=220M, AR=40M -> 260M; Liab: AP=-20M; Eq: SC=-100M, RE=-80M; PL: Rev=-150M, COGS=90M.
        # Sum: 260M - 20M - 180M - 150M + 90M = 0!
        (tmp / "tb_jp.csv").write_text(
            """ledger_code,ledger_name,period,amount,dr_cr
JP-CASH,Bank JPY,FY26 YTD,220000000.00,Dr
JP-AR,Receivables,FY26 YTD,40000000.00,Dr
JP-AP,Payables,FY26 YTD,20000000.00,Cr
JP-SC,Share capital,FY26 YTD,100000000.00,Cr
JP-RE,Opening reserves,FY26 YTD,80000000.00,Cr
JP-REV,Sales revenue,FY26 YTD,150000000.00,Cr
JP-COGS,Direct costs,FY26 YTD,90000000.00,Dr
""",
            encoding="utf-8",
        )
        (tmp / "jp_pl_monthly.csv").write_text(
            """ledger_code,ledger_name,month,amount,dr_cr
JP-REV,Sales revenue,2026-04,25000000.00,Cr
JP-REV,Sales revenue,2026-06,25000000.00,Cr
JP-REV,Sales revenue,2026-07,50000000.00,Cr
JP-REV,Sales revenue,2026-12,50000000.00,Cr
JP-COGS,Direct costs,2026-04,15000000.00,Dr
JP-COGS,Direct costs,2026-06,15000000.00,Dr
JP-COGS,Direct costs,2026-07,30000000.00,Dr
JP-COGS,Direct costs,2026-12,30000000.00,Dr
""",
            encoding="utf-8",
        )
        (tmp / "intercompany.csv").write_text(
            """reporting_entity,counterparty,doc_ref,doc_date,doc_currency,doc_amount,booked_currency,booked_amount,description
HQ,EU,INV-HQ-01,2026-06-30,CHF,94000.00,CHF,94000.00,Management fee
EU,HQ,INV-HQ-01,2026-06-30,CHF,94000.00,EUR,95000.00,Management fee
HQ,EU,INV-HQ-02,2026-12-31,CHF,6000.00,CHF,6000.00,Management fee
""",
            encoding="utf-8",
        )
        (tmp / "adjustments.json").write_text(
            json.dumps(
                {
                    "batch": "FY2026 adjustments",
                    "period": "FY2026",
                    "entries": [
                        {
                            "id": "SYN-001",
                            "entity": "HQ",
                            "date": "2026-12-31",
                            "description": "Accrue year-end consulting fee",
                            "prepared_by": "a.user",
                            "lines": [
                                {"account": "5100", "debit": "10000.00", "credit": "0.00"},
                                {"account": "2100", "debit": "0.00", "credit": "10000.00"},
                            ],
                        },
                        {
                            "id": "SYN-002",
                            "entity": "HQ",
                            "date": "2027-01-05",
                            "description": "Out of period entry",
                            "prepared_by": "b.user",
                            "lines": [
                                {"account": "5100", "debit": "5000.00", "credit": "0.00"},
                                {"account": "2100", "debit": "0.00", "credit": "5000.00"},
                            ],
                        },
                    ],
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        yield tmp
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_prompts_contain_no_source_data_specifics() -> None:
    lower_prompt = SYSTEM_PROMPT.lower()
    for forbidden in (
        "northwind",
        "fy2024",
        "2024-01-01",
        "2024-12-31",
        "je-001",
        "audit fee",
        "q3 interest",
        "jan 2025 rent",
    ):
        assert forbidden not in lower_prompt

    data, _ = ingest_all(ROOT_DIR / "data")
    msgs = build_journal_review_messages(
        data.journals[:1],
        group_name="Acme Holdings",
        period_label="FY2026",
        period_start="2026-01-01",
        period_end="2026-12-31",
    )
    assert "Acme Holdings" in msgs[0]["content"]
    assert "FY2026" in msgs[0]["content"]
    assert "2026-01-01 to 2026-12-31" in msgs[0]["content"]


def test_full_pipeline_on_completely_synthetic_dataset(synthetic_data_dir: Path) -> None:
    out_dir = synthetic_data_dir / "out"
    result, triage, written_paths, checks = run_pipeline(
        data_dir=synthetic_data_dir,
        output_dir=out_dir,
        initials="sy",
        use_llm=False,
    )

    assert result.metadata is not None
    assert result.metadata.group_name == "Acme Holdings"
    assert result.metadata.presentation_currency == "EUR"
    assert result.metadata.period_label == "FY2026"
    assert result.metadata.period_start == "2026-01-01"
    assert result.metadata.period_end == "2026-12-31"
    assert result.metadata.prior_year_as_of == "2025-12-31"

    # Journal gating: SYN-001 posted, SYN-002 rejected (2027-01-05 outside FY2026).
    assert [e.id for e in triage.posted] == ["SYN-001"]
    assert [e.id for e in triage.rejected] == ["SYN-002"]

    # Goodwill = 50,000,000 JPY / (0.94 * 168) EUR.
    expected_goodwill = (
        Decimal("50000000") / (Decimal("0.94") * Decimal("168"))
    ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    ctrl = json.loads(written_paths["control_figures"].read_text(encoding="utf-8"))
    assert Decimal(ctrl["goodwill_closing"]) == expected_goodwill

    # Missing EUR/NOK closing rate captured dynamically in sgd_bank_gbp status and null BS totals.
    assert ctrl["sgd_bank_gbp"]["value"] is None
    assert "EUR/NOK" in ctrl["sgd_bank_gbp"]["reason"]
    assert ctrl["total_assets"] is None
    assert ctrl["total_equity"] is None
    assert ctrl["sgd_bank_gbp"]["excluded_carrying_gbp"] == "10000.00"

    # Mapping override for EU 2310 -> 2300 detected dynamically from group_coa.
    assert any(i.code == "MAPPING_OVERRIDE" and i.entity == "EU" for i in result.issues)

    # Statements reflect EUR and 2026-12-31.
    bs = json.loads(written_paths["balance_sheet"].read_text(encoding="utf-8"))
    pl = json.loads(written_paths["profit_and_loss"].read_text(encoding="utf-8"))
    eq = json.loads(written_paths["changes_in_equity"].read_text(encoding="utf-8"))
    assert bs["currency"] == "EUR"
    assert bs["as_of"] == "2026-12-31"
    assert pl["currency"] == "EUR"
    assert "Acme Japan KK post-acquisition 2026-07-01 to 2026-12-31" in pl["period"]
    assert eq["currency"] == "EUR"
    assert eq["period"] == "FY2026"
    assert eq["opening_balances"]["as_of"] == "2025-12-31"
    assert eq["closing_balances"]["as_of"] == "2026-12-31"
    assert len(checks) == 4
