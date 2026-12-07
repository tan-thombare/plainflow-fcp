Before writing any code I spent some time understanding the problem and data, Particularly financial data and terms in it. 

I building this project in 3 parts. 

1. Ingestion with traceability (Deterministic code)
2. Calculation (Deterministic code)
3. AI Agent (LLM Reviewer) 

I am keeping a seperate folder named tests and keeping all test script from part 1. Keeping evals and tests from early stage helps me to catch bugs and issues from base instead of doing it after project is built.


Early on, prompt-injection defense relied on regex keyword scanning paired with deterministic structural checks (debit/credit balance, FY2024 date range, and valid/mapped accounts). This was fragile


### Missing Closing FX Rate for UK SGD Bank Balance (`sgd_bank_gbp`)

Because `fx_rates.csv` lacks a 31 December 2024 closing rate for `GBP/SGD` and Policy 3 prohibits retranslating at non-closing rates or guessing missing inputs. I set `sgd_bank_gbp` and affected statement/TB totals (`1100` Cash, `total_assets`, and `null`-propagated dependent totals) to `null` rather than treating the `23,010.00` GBP carrying amount (`40,000.00` SGD) as a known closing GBP value, while separately exposing the known balances and excluded carrying amount (`23,010.00` GBP) so the accounting identity (`known_assets + excluded_carrying_gbp == liabilities + equity`) and partial statements remain auditable. This avoids presenting an un-retranslated balance as authoritative while preserving visibility into the rest of the consolidation, at the cost of nullable fields and custom reconciliation assertions in the output schemas and tests.