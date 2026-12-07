# M08 — Financial Engine (Metrics)

| Status | Phase | Code |
|---|---|---|
| Bank metrics DONE (P1-09); GST/ITR, financials, bureau NOT STARTED | Bank metrics: 1 (P1-09) · GST/ITR: 2 · DSCR/financials/bureau: 3 | `app/engine/{inputs,metrics,emi,patterns}.py` (pure); `app/services/metrics_service.py` (DB input + persistence) |

## 1. Purpose
Compute **every number** the product shows — verified revenue, obligations, ratios, behaviour counts — deterministically from extracted and classified data. This module is the guarantee behind principle R-09.

## 2. Rules for this module
- Pure functions: inputs are domain models, outputs are `Metric` objects. No DB, no LLM, no I/O (CODING_STANDARDS §2).
- `Decimal` everywhere; no rounding until persistence (`quantize` to 2 dp for INR, 6 dp for ratios).
- A metric that cannot be computed returns `value=None` with `details.reason` (e.g. `"no_bank_statements"`, `"zero_income"`), never 0 as a stand-in.
- Every metric records its inputs in `details` (e.g. months used, transaction ids for EMIs) so findings can cite them.
- Parameters (windows, tolerances) come from the policy profile `metrics` section (M11), passed in explicitly.

## 3. Inputs
```python
class MetricsInput(BaseModel):
    declared: DeclaredFigures
    transactions: list[ClassifiedTransaction]   # bank rows + category + confidence + document_id + page_number
    statements: list[StatementSummary]          # per bank document: period, opening/closing, balance_ok_ratio
    gst: list[GstFiling] = []                   # Phase 2
    itr: list[ItrFiling] = []                   # Phase 2
    financials: list[FinancialStatementRow] = []# Phase 3
    bureau: list[BureauAccount] = []            # Phase 3
    existing_loans: list[ExistingLoan] = []     # Phase 3
    params: MetricParams                        # from profile
def compute_metrics(inp: MetricsInput) -> list[Metric]
class Metric(BaseModel): key: str; period: str | None; value: Decimal | None; unit: MetricUnit; details: dict
```

## 4. Metric catalogue (authoritative keys)

### 4.1 Analysis window (Phase 1)
- `window_months` (MONTHS): full calendar months covered by bank statements, taking the **last N** full months where `N = params.analysis_window_months` (profile default 12, min 3). A month is "full" if statement coverage spans its first and last day (allowing gaps ≤ 3 days at edges). Partial edge months are excluded.
- `window_start`, `window_end` stored in `details` of `window_months`.
- If fewer than `params.min_months_required` full months → metrics still computed on available months; M09 raises `FND_BANK_INSUFFICIENT_HISTORY`.

### 4.2 Bank credits and revenue (Phase 1)
Monthly series (period `YYYY-MM`) and aggregates over the window:
| Key | Definition |
|---|---|
| `monthly_total_credits` | Σ credit amounts in month (all categories, excl. `BOUNCE_RETURN` reversals of own debits) |
| `monthly_operating_credits` | Σ credits with category `OPERATING_REVENUE` |
| `monthly_non_operating_credits` | Σ credits in {`OWNER_CAPITAL`,`LOAN_DISBURSAL`,`SELF_TRANSFER`,`RELATED_PARTY_CREDIT`,`REFUND_REVERSAL`,`INTEREST_INCOME`,`OTHER_CREDIT`} |
| `monthly_cash_deposits` | Σ credits `CASH_DEPOSIT` |
| `monthly_unclassified_credits` | Σ credits `UNCLASSIFIED` |
| `verified_monthly_revenue` (aggregate) | **Mean** of `monthly_operating_credits` over window months. Cash deposits count as revenue only if `params.count_cash_deposits_as_revenue` (default **false**). |
| `verified_monthly_revenue_median` | Median of the same series (robustness; shown alongside) |
| `revenue_volatility_ratio` | Coefficient of variation = population std-dev / mean of monthly operating credits (None if mean = 0) |
| `non_operating_credit_ratio` | Σ non-operating credits / Σ total credits over window |
| `cash_deposit_ratio` | Σ cash deposits / Σ total credits |
| `unclassified_credit_ratio` | Σ unclassified credits / Σ total credits |
| `revenue_trend_ratio` | (mean of last 3 months − mean of first 3 months) / mean of first 3 months (needs ≥ 6 months) |
Unclassified credits are **not** counted as revenue (conservative; R-12).

### 4.3 Obligations and EMIs (Phase 1)
**EMI detection** (`app/engine/emi.py`), over debits in the window plus up to 2 months before (to see recurrence):
1. Candidates: debits with category `EMI_REPAYMENT`, or tag `NACH_ECS`, or tag `LOAN_HINT`.
2. Group by `counterparty_key`.
3. Within a group, find a recurring series: ≥ `params.emi_min_occurrences` (default 3) debits where consecutive intervals are 25–35 days and amounts within ±`params.emi_amount_tolerance_pct` (default 2%) of the series median.
4. Each series → `DetectedEmi {counterparty_key, monthly_amount=median, occurrences, first_date, last_date, transaction_ids, active=(last_date within 40 days of window_end)}`.
| Key | Definition |
|---|---|
| `detected_emi_total` | Σ `monthly_amount` of **active** detected EMI series |
| `detected_emi_count` | number of active series |
| `declared_emi_total` | from application |
| `bureau_emi_total` (Phase 3) | Σ `emi_amount` of ACTIVE bureau accounts (where EMI printed) |
| `existing_emi_total_used` | `max(declared, detected, bureau [, existing_loans])` — conservative basis for FOIR |
| `proposed_emi` | Standard amortisation: `P·r·(1+r)^n / ((1+r)^n − 1)`, `P` = requested amount, `n` = tenure months, `r` = annual rate / 12 (application rate, else profile `default_interest_rate_annual`). If `r = 0` → `P/n`. Computed with `Decimal` and `getcontext().prec = 28`. |
| `foir_ratio` | `(existing_emi_total_used + proposed_emi) / income_basis` where `income_basis = verified_monthly_revenue × params.income_margin_ratio` (profile; default 1.0 means revenue basis; lenders may set e.g. 0.20 to approximate income from turnover). None if income basis = 0. |

### 4.4 Banking behaviour (Phase 1)
| Key | Definition |
|---|---|
| `bounce_count` | number of transactions categorised `BOUNCE_RETURN` that are returns (tag `BOUNCE_PATTERN`), excluding pure charges, in the window |
| `bounce_charge_count` | count with tag `BOUNCE_CHARGE` |
| `average_daily_balance` | Mean end-of-day balance over all days in the window (carry forward the last balance across days without transactions; start from opening balance) |
| `minimum_balance` | min end-of-day balance in window |
| `negative_balance_days` | days with end-of-day balance < 0 |
| `average_balance_to_emi_ratio` | `average_daily_balance / (existing_emi_total_used + proposed_emi)` |
| `round_trip_count` / `round_trip_amount` | pairs (credit from counterparty X, debit to X) within `params.round_trip_days` (default 3) days with amounts within ±`params.round_trip_tolerance_pct` (default 5%), both ≥ `params.round_trip_min_amount` (default ₹50,000); also self-transfer in→out pairs. `details.pairs` lists transaction ids. |
| `top_customer_concentration_ratio` | largest single counterparty's share of operating credits |
| `balance_check_ok_ratio` | Σ rows balance-ok / Σ checkable rows across statements |

### 4.5 GST and ITR (Phase 2)
| Key | Definition |
|---|---|
| `monthly_gst_turnover` | GSTR-3B taxable turnover per period (series) |
| `gst_turnover_window_total` | Σ over months that are also in the bank window |
| `gst_to_bank_ratio` | `gst_turnover_window_total / Σ monthly_operating_credits` over the same months (aligned months only; None if fewer than 3 aligned months) |
| `gst_filing_gap_count` | missing return periods within covered range |
| `gst_late_filing_count` | returns filed after due date |
| `itr_latest_turnover`, `itr_latest_total_income` | from the latest AY |
| `itr_to_gst_annual_ratio` | ITR turnover for FY / Σ GST turnover for the same FY (needs ≥ 10 GST months of that FY) |
| `declared_vs_gst_annual_ratio` | declared annual turnover / GST annual |

### 4.6 Financials, bureau (Phase 3)
| Key | Definition |
|---|---|
| `dscr` | `(PAT + depreciation + finance_cost) / (annual existing debt service + 12 × proposed_emi)`, where annual existing debt service = `12 × existing_emi_total_used`. None if denominator 0. |
| `financials_to_gst_revenue_ratio` | statement revenue / GST annual turnover for the same FY |
| `leverage_ratio` | total_debt / net_worth |
| `current_ratio` | current_assets / current_liabilities |
| `bureau_max_dpd_12m` | max DPD across bureau accounts |
| `bureau_active_accounts` | count ACTIVE |
| `bureau_enquiries_6m` | from summary |

## 5. Helper functions (public, pure)
`full_months(statements) -> list[str]`, `monthly_series(txns, categories, months) -> dict[str, Decimal]`, `detect_emis(txns, params) -> list[DetectedEmi]`, `amortised_emi(P, annual_rate, n) -> Decimal`, `end_of_day_balances(txns, opening, start, end) -> dict[date, Decimal]`, `detect_round_trips(txns, params) -> list[RoundTripPair]`.

## 6. Tests and acceptance (P1-09)
Hand-computed table tests for each metric, including: no transactions; one month only; all credits unclassified; zero revenue (FOIR None); negative balances; EMI series with a missed month (interval 60 days → breaks series); amount drift just inside/outside tolerance; round trip at exactly 3 days and 5%; amortisation with `r=0`; newest-first statements (sorting is the extractor's job — engine asserts sorted input).

## 6a. Implementation notes (P1-09)
- **Verified:**
  - **Cross-checked against the synthetic generator's independent implementation** (`synth/ledger_sim._derive_metrics`) on 69 cases with ground-truth categories. All 690 compared values agree after persistence rounding: verified revenue, FOIR, proposed EMI, detected EMI, ADB, bounce count, cash and non-operating ratios, concentration, window.
  - 24 hand-computed unit tests (`tests/unit/test_metrics_engine.py`) and 1 real-Postgres test (`tests/integration/test_metrics_postgres.py`).
  - 7 deliberate code breaks, each caught.
  - Every Phase-1 catalogue key is produced even with no data (value None + reason), and no key outside the catalogue.
- **Window:** coverage = union of statement periods (first/last transaction if none was printed), joining gaps ≤ 3 days. A month is full if coverage starts ≤ day 1 + 3 and ends ≥ last day − 3. The window is the last N full months; months without credits count as 0. With no full months, `window_months = 0` and the window-dependent metrics are None with reason `no_bank_statements` / `no_full_months`; `proposed_emi`, `declared_emi_total` and `existing_emi_total_used` (= declared) are still produced.
- **EMI detection:**
  - group by counterparty, then by amount (±tolerance of the cluster median, so two loans with one lender stay apart);
  - chain on 25–35-day gaps. A gap > 35 days ends a series; a debit < 25 days after the previous one is skipped;
  - a series needs ≥ `emi_min_occurrences` debits, all within tolerance of the median;
  - active = last debit within 40 days before the window end;
  - **`BOUNCE_RETURN` rows and bounce-tagged rows are never candidates** (D-048): monthly "NACH RETURN CHARGES" carry `NACH_ECS` and a fixed amount.
- **Balances:** per account (masked number; statements of one account merged), carried forward and summed across accounts. The engine rejects unsorted input. Round trips: credit then debit, same counterparty key or SELF_TRANSFER → SELF_TRANSFER_OUT, ≤ N days, |debit − credit| ≤ tolerance × credit, both ≥ minimum; each transaction is used once.
- **Details:** JSON-safe (Decimals/dates/UUIDs as strings). Ratios carry numerator/denominator; EMI series carry transaction ids; bounces carry transaction ids; round trips carry id pairs.
- **Service:**
  - `compute_and_store_metrics(db, analysis_run_id, application_id, submission_id, spec)` reads `bank_transactions` joined to this run's `transaction_classifications` (missing → UNCLASSIFIED);
  - only statements with extraction status EXTRACTED/PARTIAL are used; excluded ids go in `window_months.details.excluded_statements` (D-048);
  - persistence rounding is INR 2 dp, ratio 6 dp, counts whole; the run's rows are replaced on recomputation; not committed.
- **Not built:** `bureau_emi_total` and the §4.5–4.6 metrics (Phase 2/3).

## 7. Dependencies
Domain models only. Parameters from M11. Consumers: M09, M10, M13.
