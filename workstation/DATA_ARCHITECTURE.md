# QuantDesk data architecture

**13 December 2026 · Local research inventory**  
A price tells us what traded. A membership record tells us which company belonged to an index. A release timestamp tells us when a strategy could use that information. QuantDesk keeps all three separate.

```mermaid
flowchart TD
    A["NSE Indices PR, TRI and circulars"] --> B["Raw archive with SHA-256 and receipt time"]
    C["NSE actions and EQ bhavcopy"] --> B
    B --> D["nse.sqlite • quotes, events, notices, benchmarks"]
    E["Upstox bars, roster intervals, snapshots and macro series"] --> F["focus.duckdb • stock, panel, observations"]
    G["Versioned disclosures CSV"] --> H["vintages.sqlite • release history"]
    H --> I["As-of lookup at 16:00 IST"]
    D --> J["Discovery and company evidence"]
    F --> J
    I --> J
    D --> K["Research v2 • TRI and review windows"]
    I --> K
    F --> K
    K --> L["v2.sqlite • trials and cohorts"]
    L --> J
    J --> M["Research tools and Qwen context"]
```

## How to inspect your copy

Run from the repository. The standard launcher refreshes sources before opening the full terminal, attempts nine missing legacy sessions and publishes long daily datasets when the catalog advances. Close competing writers before maintenance. The raw archive and databases stay on the local disk.

```bash
bash start-quantdesk.sh
# Read-only inventory after initial setup
bash start-quantdesk.sh evidence --audit
# Research plan only
bash start-quantdesk.sh v2
```

In Discovery → Nifty 50 & Gold, choose a date and open Official archive coverage. Check the PR and TRI separately. A missing roster leaves the historical basket blank. In Python research, try MARKSANS with NIFTY50_TRI and GOLD. Each series has a separate calendar. A comparison needs a common observation window.

For deliberate maintenance, `bash start-quantdesk.sh evidence --offline` rebuilds the evidence database from cached files. The optional `evidence --daily-from 2004-01-01 --until 2013-12-31` downloads legacy weekdays including possible holidays. The startup resume queue uses actual PR sessions including special sessions. Audit the result. A valid archive date does not guarantee every security traded on it.

## Source contracts and limits

| Input | Local observations | Research rule |
|---|---|---|
| [NSE Indices](https://www.niftyindices.com/reports/historical-data) | PR from 1996-01-01, TRI from 1999-06-30 through 2026-12-11 | Retain pre-launch history as supplied. Use TRI for v2 comparisons. |
| [NSE archives](https://www.nseindia.com/all-reports) | 2004–2013 all 2,493 PR sessions, 2,777,415 rows of raw EQ OHLCV, symbol and ISIN where supplied | Parse legacy zip and check timestamp. Do not splice into adjusted vendor returns. Last trade alone cannot prove delisting. |
| [NSE corporate actions](https://www.nseindia.com/companies-listing/corporate-filings-actions) | 41,033 EQ rows across 23 annual responses, no broadcast timestamps in this extract | Show subject and ex-date. Require independent disclosure time for predictive use. Do not apply these again to adjusted bars. |
| Membership intervals and circulars | Reconstructed 2014-01-02 onward, 2,944 of 3,196 sessions with 50 closes | Historical symbols may be missing or renamed. Match dated ISIN and merger terms before certifying. Review windows use next day after a matched printed date until effective date, a proxy for availability. |
| Community weights | 216 dates in 2008–2025, including extrapolation. Zero complete imported daily weight sessions | Snapshot and price-drift estimates stay separate. Early partial lists are excluded. Never project today's roster backwards. |
| Upstox daily equity basket | Current 50, 2016-01-01 through 2026-12-11 | Terminal readiness and exploration only. Current membership introduces survivorship bias. |
| Gold, oil, volatility | COMEX USD gold from Dec 2016, Brent from May 1987, VIX from Jan 1990 | Preserve units, rolls, holidays and release timing. USD futures are not Indian landed gold or MCX fills. |
| Rain and crops | Monthly rain 1901–2017, daily subdivision observations Apr–Dec 2026, crop observations 1966–2021 | Mixed sources, sparse coverage. Revised observations without release dates stay descriptive. |

### Revisions and weights

Import with `bash start-quantdesk.sh v2 --import-releases releases.csv`. CSV header follows. Use consistent units, a timezone offset, the actual source URL and a stable identifier for each revision. The importer validates structure. Source authenticity and historical completeness require separate review.

```csv
symbol,field,period,available_at,value,unit,revision,source
```

Use the effective date for membership period, 1 for entry and 0 for exit. A later correction must have its own publication time. Conflicting records at the same time roll back the import. The as-of query requires both period and publication by the decision cutoff. See [vintages.py](data_layer/vintages.py) for all fields.

Estimated weight = 100 × raw close × shares × float factor / sum of all 50 such capitalizations. Through 25 June 2009 the factor is 1. From 26 June it must be disclosed. Missing inputs block the estimate. Historical shares, corporate action adjustments and investible factors have not been fully sourced. Only independently reconciled official weights can establish exact replication.

## Claude audit implementation and remaining gates

| Stage | Implemented | Still required |
|---|---|---|
| G0 data | Date guards, revision storage, archive audit, roster and TRI calendar checks | Dated identity chains, official daily members and weights, actions, release coverage and leakage controls. Blocked. |
| G1 signal | S5 residual momentum and volume reversal, S10 overnight spread, partial S6 review windows, Spearman IC, Newey–West and CUSUM | S1–4 and S7–9 need real releases for language, quality, quarterly EPS, promoters, group, supplier and delivery. Yearly and quintile tests remain. |
| G2–3 cost and overfitting | Assumed current fees, impact estimate, no-trade threshold, deflated Sharpe with a 311-trial floor plus v2 attempts | Historical dated costs, measured spreads, complete trial registry, doubled costs, PBO and SPA |
| G4 portfolio | Fixed ridge with shrinkage, 20 matured cohorts minimum, five-session embargo, long-only cash budget, covariance shrinkage and liquidity limits | Nested tuning, sector adjustment, hedge and independent stress validation |
| G5–8 | Development ends 2024-09-30. No automatic promotion. | Stress suite, sealed holdout, forward evaluation and separate live approval |

Only an explicit `bash start-quantdesk.sh v2 --run` starts the experimental simulation. It uses 2016 onward adjusted prices, reconstructed membership and five-session cohorts. A forecast is a close-to-close market residual. Simulated P&L starts at the next open and includes costs. These metrics have different meanings. Missing exits stop the trial. Daily marks, costs, features covered and outcomes commit at each cohort. The run ID records a revision hash. An interrupted trial preserves completed cohorts. Automatic v2 resume is pending.

## Qwen evidence workflow

Company lookup can suggest a spelling correction. Check the issuer and ISIN before attributing filings. The writer receives fiscal periods, Python results and selected exchange actions. Missing or inconsistent inputs must remain visible. The intended next layer is a dated entity graph linking issuers, instruments, filings, suppliers, sectors and events. Every edge should carry its source, validity dates and disclosure time. For a claim, retrieve matching records, calculate in bounded Python tools, cross-check independent evidence and return a linked explanation with contrary evidence. A full graph and independently verified claim tracing remain open.
