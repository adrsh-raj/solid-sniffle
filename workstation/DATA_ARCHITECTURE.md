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

## Issuer evidence and missing prices · December 2026 update

This audit supersedes the initial price coverage above. From 2014-01-02 to 2026-12-11 all 3,196 reconstructed sessions now display 50 closes. The repair ledger contributes 374 raw EQ prices across 252 exchange sessions. It records source ticker, session, ISIN where reported, exchange URL and file hash. Four lookups use old tickers with matching ISIN. Raw fills appear only in the display panel. The adjusted price matrix and its eligibility rules remain unchanged. Historical membership, delisting proceeds, adjusted returns and index weights require separate verification.

### Reproduce and inspect

Run from an initialized installation. The issuer store and raw downloads stay local. Source files and response availability can change.

```bash
bash start-quantdesk.sh issuers
bash start-quantdesk.sh issuers --symbol INFY
# Full refresh including reports, XBRL documents and missing raw prices
bash start-quantdesk.sh issuers --sync
# Reprocess cached responses
bash start-quantdesk.sh issuers --offline
```

Full refresh queries current and historical roster symbols plus MARKSANS and UNITDSPR. Startup checks recent announcements, ownership reports and results on an initialized store over a four-day lookback with a limited document batch. Run full sync after a longer gap. An unavailable source does not erase older accepted filings. Empty and partial responses can leave coverage gaps.

| Issuer ledger | Records | Interpretation |
|---|---:|---|
| Announcements | 127,124 | 84 symbols, Jan 2014 to Dec 2026. Categories derive from subject lines. A notice may be a clarification, cancellation or proposal. |
| Ownership | 3,706 | 83 symbols. XBRL supplied 2,489 total share counts across 76 symbols. Public ownership is separate from index float factors. |
| Results metadata | 9,040 | 82 symbols through Dec 2024. 1,605 basic EPS and 1,604 revenue observations were extracted from consolidated quarterly reports. |
| Rejected inputs | 836 | Identity, time, revision or value checks failed. Retained in raw responses for review. |

The key combines kind, symbol, source record ID and publication time. The later available exchange timestamp is used. Revisions are retained separately when the record ID or timestamp changes. The reported ISIN can refer to another share class. Symbol matches are research evidence and require identity reconciliation.

Discovery shows the latest period available by 16:00 IST on the observation date. Research displays source links. Qwen receives a bounded subset. V2 reads parsed consolidated quarterly basic EPS with unambiguous timestamps. Imported EPS histories take precedence per issuer. S3 measures seasonal change in earnings. It does not measure analyst consensus surprise. At the 2024-09-30 cutoff, 32 symbols have 13 consecutive periods. Other eligibility checks still apply.

### Source history and dated checks

Use `bash start-quantdesk.sh issuers --symbol INFY --as-of 2023-06-30` to limit issuer results to disclosures available by 16:00 IST. This filters exchange availability, not the time a local copy was first acquired.

The issuer downloader now archives fetched JSON payloads before local filtering and new XBRL documents by SHA-256 under issuer-source/bronze. The SQLite manifest retains URL, receipt time, digest and format. Existing cached JSON envelopes can be preserved with `bash start-quantdesk.sh issuers --preserve-cache`. These transformed files retain a legacy label. This archive is scoped to issuer downloads.

Run `PYTHONPATH=.:src workstation/.venv/bin/python -m unittest workstation.tests.test_membership_history` to check reconstructed membership across the HDFC exit and 2024 replacements. These checks do not certify publication dates or historical index weights.

## Market intelligence · 14 December 2026

Open Discovery → Intelligence. Selecting an object creates a local DuckDB read model on first use. This requires an initialized focus database and locally accessible catalog Parquet files. Source file size and modification time changes invalidate the cached model. The revision is an invalidation fingerprint. Use the separate source hashes to inspect evidence.

| Object | Evidence and time semantics |
|---|---|
| Security or index | Up to 252 eligible quotes. Open a point for the instrument, date, catalog content hash, Parquet path and timestamps. Adjusted historical bars may reflect later corporate actions. |
| Factor | USD gold futures, Brent, USDINR, US 10Y. Recorded release schedules can be estimates. Dates reflect the source calendars. |
| Membership | Reconstructed links are retrospective. The separate dated roster requires a complete day file with 50 distinct symbols and ISINs available by the cutoff. Structural completeness does not certify the source. |
| Events | Recent issuer filings and matched index reviews. Review availability uses the day after the printed notice. Amber markers attach to the first displayed observation available after release. |
| Investigation | A frozen sample of both series and up to twelve recent disclosures. The SQLite registry retains mechanisms, trial attempts, controls and decision reasons. Search for rejected cases or export a case as JSON. |

The market date sets a 16:00 IST ceiling, capped at the current time. The optional local cutoff also filters observations by catalog receipt. It hides membership and documents whose receipt history cannot be established. This does not recreate deleted vendor vintages. Graph research states refer to the current registry, separate from historical observations.

**Saving never runs a study.** The explicit estimate button uses eligible history through the earlier of the case date and 30 September 2024. Driver changes are percent returns except US 10Y changes in percentage points. The response is a subsequent non-overlapping target return over the chosen number of observations. At least 60 pairs are required. The directional statistic is correlation. The comparison uses 199 deterministic block permutations plus circular shifts of at least five observations in both directions. Tail fractions are diagnostics. Dependence, missing observations and repeated trials limit their interpretation. The count covers this registry only. No certified exposure, Sharpe claim, order or automatic promotion follows.

Qwen can request only prices, events, membership or coverage in the selected dossier. No SQL or arbitrary code is executed from model output. Inspect the evidence packet before using its interpretation. Full citation verification, document span extraction, rainfall mapping and cross-engine validation remain separate work.

## 14 December 2026 · Data intelligence center

Open **Discovery → Data center** for the local registry, source links, checksums, row previews and export. The existing strategy, Research and Intelligence views retain their previous inputs.

```bash
bash start-quantdesk.sh data-center             # local report
bash start-quantdesk.sh data-center --offline   # rebuild and audit cached inputs
bash start-quantdesk.sh data-center --sync      # fetch public sources and rebuild
```

The explicit sync downloads the source list in `data_layer/center_sources.py`. It uses existing local NSE evidence, issuer files and focus database for reconciliation. It makes no new NSE web requests. A clean installation needs those three local inputs for the corresponding derived tables. Inspect refresh failures before reading a prior snapshot as current.

Under `QUANTDESK_HOME/data-center` (default `private-data/workstation/data-center`), `bronze/<sha256>` contains original bytes. SQLite `registry.sqlite` records receipts, the current `dataset_registry`, historical audits and refresh failures. Read the active `relative_path` under `silver/P0` through `silver/P3` from the registry. Globbing versions double-counts records. `parquet_sha256` covers the physical output. For derived tables the source checksum covers the CSV serialization before adding audit columns. Keep source files private and check original licences before reuse.

| Tables | Interpretation |
|---|---|
| equity, delivery_candidates, adjusted_gaps | Rohan Rao's selected EQ archive. Match date and as-traded symbol. Delivery uses quantity divided by volume with the published fraction as a cross-check. The gap audit covers 2016-01-01 through 2024-09-30. |
| changes, intervals, snapshots, validation, renames | Marketcalls secondary reconstruction. Preserve dummy and extra lines. End dates are exclusive. Current symbols are lookup aids only. |
| action_candidates, partial_adjustment | Retrospective split and bonus factors only, up to each raw series end. No dividend return, merger bridge, complex actions or identity certification. |
| flows, cash_checked, cash_review | Arunkumar237 cash archive. Ambiguous dates in this specific file require month first. Check both net identities and the local PR calendar. The denominator counts sessions within the observed span. |
| issuer_review | Consolidated OneD facts with original ticker and XML checksum. Bank interest is separate from sales. Exclude ambiguous annual and half-year labels. Review ISIN changes and demergers individually. |
| usdinr, us_real_curve | Joined Federal Reserve H.10 and Treasury real yield histories. Component tables overlap the joined tables. |
| cot, gold | CFTC combined COMEX positions use report dates. DataHub gold uses one observation per year before 1960. |
| rain, World Bank indicator codes | Monthly subdivision rainfall and annual Indian indicators. Period starts identify the period. Annual completeness counts years between observed endpoints. |

Unknown expected observations, quality scores and release timestamps stay null. Research rows remain ineligible for simulation. Eligibility requires at least 98% coverage, verified identity and release evidence, followed by a separate review. Reading `day` as a publication date would leak future information.

## Constituent timelines

Discovery → Timelines reads a separate retrospective index of evidence. Use `bash start-quantdesk.sh timelines --symbol ASIANPAINT` for one coverage report, or `bash start-quantdesk.sh timelines --rebuild` for all symbols. After updating the application, run `bash start-quantdesk.sh data-center --sync` once if the additional corporate action archive is missing. The API rebuilds the local SQLite file when the source database signatures change. Records are paged in groups of 40.

- Each interval includes its start and excludes its end. Multiple spells are preserved. An archive floor is a lower bound on the observed history. Earlier dated snapshots and raw prices do not establish continuous membership. The 2014 window remains incomplete.
- The original focus panel stays unchanged. The timeline applies reviewed changes from the CNX Nifty notice of April 2015, the February 2016 review, the accelerated March 2020 removal and the July 2020 replacement. Follow the Circular links for the original documents. Matching archive intervals can share an upstream source. They do not certify membership. Extra DVR and temporary dummy securities do not count as regular constituents.
- The timeline compares the panel instrument key with the same month's Marketcalls identifier. A difference may indicate a changed ISIN or a vendor using a later identifier. This test is retrospective. No identifier is silently replaced.
- Member prices retain their origins. VEDL and SSLT use the dated symbol transition in the local equity archive. PNB uses separate vendor quotes. Early NSE prices retain their original symbols and file references. Company actions and filings can extend beyond membership. The optional membership filter applies to the event date or filing publication date.
- Scheme links record share entitlements separately from index exits and price adjustments. They do not value successor shares, settle fractional entitlements or create fills. The history filter controls displayed event dates only. This dossier is not a point-in-time input to the scanner, model or trading simulator.
