# QuantDesk • Nifty 50 and Gold

[Data architecture, source coverage and research gates](workstation/DATA_ARCHITECTURE.md)

Linux, Python 3.11 with venv. Run from the existing solid-sniffle directory. A checkout needs Node.js and npm for the initial UI build.

```bash
bash start-quantdesk.sh
```

Default launch uses the existing workstation market catalog. It verifies named copies of saved Parquet datasets under private-data/workstation/archive/saved-datasets and keeps original paths intact. The inventory identifies each copy by name, original file and SHA-256. This local archive shares the same disk. It does not back up the full market catalog.

The launcher updates the Nifty roster, checks daily Upstox bars for the index and 50 members, fetches COMEX gold, US real yield, VIX and Brent, then rebuilds focus.duckdb before serving http://127.0.0.1:8767. Historical percentages are fetched if absent. Check dates and partial-update warnings on the dashboard. In case of a provider failure cached inputs are retained. A failed rebuild keeps the previous database. Other factors follow their separate update schedules. No strategy trials run.

Use QUANTDESK_OPEN_BROWSER=0 to suppress browser opening, or PORT=8768 to change ports. The standard terminal opens with every panel and shortcut. Only the saved dataset selector is filtered to Nifty 50, constituent equities and gold. Use Discovery → Nifty 50 & Gold for refreshed coverage. Run `bash start-quantdesk.sh --full` to show the full saved dataset list without the foreground refresh.

The ZIP contains code and built UI. It excludes private datasets, credentials, model weights, replays and the virtual environment. From an existing checkout, use its original directory for snapshots with relative paths. In a fresh directory, import real data or configure QUANTDESK_HOME to reference a compatible catalog with resolvable paths. Back up that catalog before opening it with new code. Avoid concurrent DuckDB writers from separate processes.

## Daily research and saved terminal runs

Use the existing repository and its local data directory. The launcher accepts commands before opening the UI. Keep the system awake during downloads and long scans. Keep credentials in the existing local configuration. Never commit private data.

### Inspect and refresh

```bash
cd /home/kali/Videos/solid-sniffle
bash start-quantdesk.sh daily status
systemctl --user status quantdesk-feed-sync.timer
systemctl --user list-timers quantdesk-feed-sync.timer
journalctl --user -u quantdesk-feed-sync.service -n 40 --no-pager
```

The existing Kali user timer calls the full scheduler on weekdays at 18:45 IST. It needs an active user systemd manager. A persistent timer can catch up when the manager starts. If the existing timer is inactive, run `systemctl --user enable --now quantdesk-feed-sync.timer`. The installed service uses the original working directory. A fresh clone on another machine needs its own scheduling. Restart an older running QuantDesk server after upgrading. Use one scheduler per catalog.

```bash
bash start-quantdesk.sh daily run
bash start-quantdesk.sh daily reports
```

The first command starts a real incremental refresh and can use provider credits. The second prints the last 20 web evidence records. To seed the journal only from already downloaded data, use `bash start-quantdesk.sh daily import-local`. A local-only import does not check live credentials or generate historical calls to Qwen.

- The normal market feeds continue through the existing scheduler. Additional research rotates ten companies per run day for Upstox financial statements and corporate actions, and two for Tavily discovery, direct source extraction and Qwen summaries. The pool uses locally mapped active Nifty 200 equities plus MARKSANS, CIPLA and SUNPHARMA where present. This is not daily coverage of every company's disclosures. An exchange-oriented fallback can result in two Tavily searches per selected company. Public search queries contain the symbol and date. Qwen receives the research excerpts at the configured model host.
- Set QUANTDESK_COMPANIES_PER_DAY (1–50), QUANTDESK_WEB_PER_DAY (0 up to company limit), or QUANTDESK_DAILY_RESEARCH=0 in the executing environment. For the existing timer use a systemd service override. Shell-only changes do not change that timer. Web discovery is attempted at most once per selected company and date to control cost. Other failed items get up to three attempts across same-day reruns. Review partial, stale or interrupted tasks in daily status. A configured key does not guarantee provider quota or a running model.
- The existing market catalog and Parquet files remain authoritative for structured feeds. The new daily.sqlite journal saves observations, hashes, provider payloads, source URLs, model notes, first-observed bars and company features. Later provider revisions never rewrite those first-observed prices. Web claims remain qualitative. Archived financial values become usable for daily follow after observation, never retroactively at fiscal period end. Historical dated factors still require the existing CSV with release times.
- Daily follow uses observed session dates, current sectors, latest available annual margin and the sign of same-day net FII cash flows where present. Missing price feeds can delay or distort holding periods. Check daily status for gaps. Old imported prices do not trigger past signals.

### Review the plan before heavy work

```bash
bash start-quantdesk.sh scan --basket NIFTY50 --assume-current --quantity 10 --lookback 20 --horizon 5 --follow --plan
```

The plan resolves the dataset without running a trial. Quantity 10 is an example per independent signal. One share can make fixed commissions dominate small trades. Change it explicitly for your experiment. Remove --plan only to start the local historical run.

```bash
bash start-quantdesk.sh scan --basket NIFTY50 --assume-current --quantity 10 --lookback 20 --horizon 5 --follow
bash start-quantdesk.sh scan --list
bash start-quantdesk.sh scan --resume RUN_ID
```

- Ctrl+C pauses. The discovery.sqlite ledger commits by session, with each signal, fee detail, exit and outcome persisted in the same transaction as its checkpoint. An interrupted transaction rolls back. Resume only with unchanged source code, tariff and input revision. Use the original ID printed at startup. To inspect runs in the browser, open Discovery and select trial history.
- Default base engines run once per eligible decision date. ML may fit after enough mature labels. For larger runs, use --basket NIFTY200 or --combinations equal or weighted. The latter two request 255 or 311 variants before missing-data filters. Sweeps can take many hours and substantial disk space. Avoid concurrent jobs and changing source while running. No time estimate is guaranteed.
- The assumed scenario applies a pinned standard Upstox delivery price list to every date. It uses ₹20 per executed order, ₹20 per sale debit, delivery STT, NSE charges including IPFT, SEBI, stamp, GST and --slippage basis points per side (default 5). The scenario uses independent orders, with no shared daily DP netting, and a minimum two-session horizon. See https://upstox.com/brokerage-charges/ and workstation/engine/delivery.py. It does not establish actual historical costs. Vendor-adjusted prices, unavailable exits, missing signals, current constituent lists and corporate actions can bias results. Check the excluded fill count. Verified historical mode still fails closed.
- Opt-in --follow creates a separate follow-RUN_ID after completion. It waits until after the full original dataset and enrollment date, needs a fresh lookback, and scores only observed current closes after 16:00 IST. It keeps the enrolled basket fixed. No retroactive picks, automatic parameter sweeps, model refitting, or live broker orders. It starts its own outcome sample for forecasts. Heavy runs do not start on the daily timer. Use `bash start-quantdesk.sh scan --unfollow RUN_ID` to end tracking without deleting history. Use --enroll RUN_ID to retry a failed registration on a completed --follow run. Code changes can pause observation to prevent mixing revisions.

## Local acceptance checklist

1. Stop the old server with Ctrl+C. Run `bash start-quantdesk.sh` from the project folder. Open http://127.0.0.1:8767 and hard refresh with Ctrl+Shift+R. Startup does not launch a scan.
2. Open F9 Research. Search MARKSANS and pick the exact NSE equity. If daily history is missing, use **Download daily prices (Upstox)**, follow the job in F8, then repeat the search. Fundamentals and daily prices have separate coverage.
3. In F9, try **Search online** for “Marksans Pharma revenue growth and expansion”. Check the overview, numbered citations, conflicts and original links. With no key or readable originals, expect a coverage notice. For **Latest filing**, compare the subject and collapsed source excerpt with the PDF. Select **Summarize this filing with Qwen** and check the page references and coverage.
4. Open F10 Discovery → Python research. Use **Reopen saved report** to inspect existing results without another model call. For a fast new analysis enter `MARKSANS, CIPLA` in NSE symbols and `NIFTY50_INDEX` in catalogue IDs. Ask “Compare annual revenue, margins and risk against Nifty.” Select **Python only**, leave refresh off, run, then check coverage, fiscal rows, charts, risk and regression. Missing evidence stays blank. Download JSON.
5. For Qwen, clear **Python only** and repeat. While it runs switch to Research, check your previous result and return to Discovery. Expect an activity spinner, elapsed time and per-stage counters when totals are known. Click a chart point for its own explanation. A failed model leaves Python evidence available. Upstox refresh is optional and can require a valid token. Switching tabs preserves the workspace during the page session. Reloading clears unsaved form state.
6. Open Opportunity scanner. Use a real NSE daily equity basket, **Ranks only**, **Snapshot**, **Momentum**, lookback 20. **First decision** is the earliest allowed ranking session after warm-up. Blank starts at the earliest eligible session. Check the displayed date range and choose **Last development session only** for a small local check. Your old blocked record remains in history. Scan creates a new trial. Only click **Scan & rank opportunities** when ready for local historical computation. Check the new trial ID, ranking and exclusion count. To test pause and resume use a longer window. Changing inputs or code requires a new trial.
7. In ranks-only mode an invalid open, close or volume excludes the affected stock until its entire lookback is tradable again. No price imputation. Snapshot can suffer survivorship bias. Dated Nifty membership needs historical evidence. Base engines may skip missing sector, factor or model inputs. No probabilities or net returns are produced by ranks-only trials.
8. Expand **Verified delivery costs** and select **Check date coverage without running**. Uncovered periods should remain blocked for verified replay. Avoid launching model training or combination sweeps during a simple smoke test. Read the forward paper requirements below before using a dedicated forward snapshot.

## Index constituents and Qwen retries

- F10 → Opportunity scanner → Historical snapshot → SINGLE (NIFTY50_IDX) or INDEX. Choose **Constituent equities**. The selected index identifies a roster. QuantDesk resolves NSE equity IDs against a separate local daily equity basket. The decision range and holdout come from that basket. Check the basket name, roster timestamp and member count before starting. This workflow never trades an index.
- Nifty 50, 100, 200 and 500 require complete snapshot IDs in one equity dataset. A partial match blocks that option. Even with full ID coverage, a later IPO or unavailable bar can make a security ineligible on a particular date. The scanner reports the eligible count for the processed session. Choose **Ranks only** or **Assume current Upstox costs**. The universe stays on **Snapshot**. Do not interpret results as historical index performance. Current constituents carry survivorship bias.
- F10 → Python research → Reopen saved report → **Generate Qwen brief from saved data**. The original report remains unchanged. The brief uses up to four recent available fiscal rows per issuer and the first twelve regression pairs. Use **Explain financials** for all available years, or select a specific statistical section. Click **Download report** to export the displayed revision. Python-only calculations and Qwen-backed calculations should agree for identical evidence.
- Generation reads Ollama response chunks as they arrive. The request can take longer than the default 300-second inactivity timeout as long as data continues arriving. QUANTDESK_QWEN_IDLE_SECONDS controls that interval. If a timeout recurs, check the configured Ollama host and model with `ollama list` and `ollama ps`. An interrupted answer is discarded. A saved Python report can be used for another attempt without repeating the original download.
- F9 → Search online generates a new cited overview. Compare each section with its links. Model interpretation can be wrong even when cited figures appear in a source.

## Research

- F9 → Search online. Configure TAVILY_API_KEY or ~/.config/quantdesk/tavily.key. Corporate searches can make a second Tavily request for exchange documents. Queries go to Tavily. Original pages are retrieved separately. Redirects, over-limit downloads, unreadable pages and injection flags can reduce coverage. Ranked citations check IDs and numeric presence, which cannot prove that the interpretation, units, independence or selected period are correct. Check the original. Web PDF search picks a relevant page.
- F9 → Company → Latest filing → Summarize filing. The dedicated NSE reader checks all pages of HTTPS exchange PDFs up to 24 MiB. Empty pages need OCR. Images, charts and table structure may be lost. Page links and extracted text remain when generation fails. Long documents make several local calls.
- Start Ollama with qwen3:4b available on 127.0.0.1:11434 for generation. QUANTDESK_MODEL and QUANTDESK_OLLAMA_URL override the local default for these tools. Only use trusted hosts. The model receives excerpts and research data.
- F10 → Python research. Enter NSE symbols or catalogue IDs and a question. With blank selectors Qwen proposes entities. Check the resolved names. Upstox refresh requires explicit symbols and a configured token. Existing stored fundamentals may lack the newly added annual statement. Price data comes from the local market store. FY 2016–17 onward shows gaps where unavailable. Annual consolidated INR crore values take priority over sums of four quarters. EPS is annual only. Growth is blank for nonpositive bases. Ratios and latest revisions are descriptive, never used as point-in-time inputs.
- Qwen can choose up to four successive read-only tools. Remaining standard tables are computed automatically. Some model contexts use bounded excerpts. Regression uses pairwise date joins, ordinary least squares and unadjusted two-sided slope p-values. Returns on unmatched trading calendars can span different intervals. Flow levels use INR crore. Results are exploratory. JSON export includes underlying observations, coverage and notes.

## Local execution boundary

Only start a scan when ready. Use F10 or stop the web process and run the CLI from the same directory.

```bash
bash start-quantdesk.sh scan --help
bash start-quantdesk.sh scan DATASET_ID --signals-only
bash start-quantdesk.sh scan DATASET_ID --resume RUN_ID
```

The default CLI mode without --signals-only or --assume-current requests verified delivery and can fit a walk-forward ridge model. The --snapshot flag explicitly selects a fixed, potentially survivor-biased basket. Nifty 200 requires exactly 200 eligible dated members per session. Ctrl+C pauses a CLI trial. Resume checks input, tariff and code revision. The scanner saves one decision session per SQLite transaction under QUANTDESK_HOME/discovery.sqlite. The default root is private-data/workstation. The historical blotter tracks independent replay signals. Forward paper tickets use new observed bars. No broker orders, live fills or portfolio-level netting.

Use daily NSE equity data with timestamp, symbol, open, high, low, close, volume and available_at. Include instrument_id when available. Use IST session times. Record real availability between 15:30 and 16:00, ensure session completeness and check corporate actions. Provider-generated availability equal to bar time does not independently prove release time. The scanner excludes the registered final holdout. By default it needs 20 warm-up sessions before the first decision. Ranks-only mode allows known vendor-adjusted prices, produces no fills, no net returns and no calibrated forecasts. Verified replay needs raw action-free prices.

F10 accepts a snapshot-specific immutable CSV with symbol, available_at, source, sector, fundamental, macro. Each row is a complete release snapshot for one security. Use dated original release evidence. The latest known record by 16:00 IST applies. Values are supplied by the researcher, with higher fundamental scores preferred and macro representing a signed multiplier on momentum. The app checks schema and timing but cannot independently certify uploaded sources. Missing factors are skipped. Sector rotation uses mean 20-session momentum. Statistical arbitrage is a long-only relative-value score based on negative standardized log spread to sector peers. It does not simulate a hedged pair. Other scores use 20-session momentum, five-session reversal, percentile combinations and ridge ranking on matured trial labels.

Each engine ranks up to five signals. An independent pick buys at next open and exits at close of holding session H. Fixed slippage applies per side. Missing exit bars block the trial. The last H signals per series may be pending. The database separates prediction, entry and outcome. Expected return is mean prior net return. Probability is the empirical profitable fraction. Both require 30 disjoint prior outcomes for matching engine, rank and breadth regime, excluding exits on decision day. This is a historical frequency estimate without external calibration validation. Error is actual minus expected in percentage points. Yearly figures are means over matched forecasts by signal year, not compounded annual returns. Ranking many groups introduces selection bias. No performance or deployability claim follows.

## Cost coverage

F1 india_delivery with VERIFIED_HISTORICAL and F10 verified replay resolve dated standard-plan NSE delivery tariffs. The generic illustrative row retains its original status. Manual API entries cannot self-verify. The built-in full rate window is 9–12 December 2026 only. It starts at the repository's recorded DP4A calibration date and ends at the tariff review cutoff. This is a published standard-plan model, not a reconciliation with private contract notes. The older Upstox API calibration uses a different exchange coefficient. The dated resolver uses the published combined exchange/IPFT rate and applies GST to brokerage, exchange and pre-tax DP. Each independent single-symbol daily trial pays one DP debit per sell. Compare with real contract notes before relying on rounding or account-specific pricing.

This window alone cannot support a multi-year replay, the default five-session exit or 30-sample calibration. An uncovered session blocks verified results. Do not switch to illustrative costs to represent verified returns. The October 2024 announcement and current tariff show different DP prices. Earlier exchange-only dates do not verify total fees. To extend coverage, review dated account-plan and exchange originals, prepare a JSON array matching CURRENT in workstation/engine/delivery.py, include component references, pin the manifest filename and SHA-256 in REVIEWED and test both sides of every boundary. No credentials or account statements belong in source control.

- https://upstox.com/brokerage-charges/
- https://upstox.com/announcements/updates/revision-in-transaction-charges-from-1-october-2024/
- https://assets.upstox.com/website/forms/individual-account-opening-form.pdf#page=17
- https://upstox.com/help-center/t-264072/
- https://upstox.com/developer/api-documentation/get-income-statement/

## Validation

Run workstation/.venv/bin/python -m unittest workstation.tests.test_discovery -v for small protocol tests. To rebuild the bundled UI use npm ci and npm run build under workstation/frontend. Live provider responses, account pricing, real backtests, model training, sweeps and deployment are outside this fixture verification.

## December continuation

F9's company explanation and pair comparison now open the Python report directly. F10 also accepts a free-text question with no manual entity selections. Explicitly select NSE symbols to request a fundamentals refresh. Saved research JSON lives under QUANTDESK_HOME/analysis_reports. Chart clicks reference a SHA-256 report ID and a selected point. Figures, annual coverage and relationships are retrieved server-side, with evidence fallback when Qwen cannot respond. Figures with explicit scope, fiscal period and INR scale can be compared across excerpts. Read both originals before accepting the preferred figure. This comparison is a heuristic and can miss different accounting definitions, entity boundaries or restatements.

### Local discovery

Default lookback is 20 sessions. A daily publication timestamp must fall between 15:30 and 16:00 IST and be no earlier than its bar. Check cost coverage in F10 without running a trial. A calendar interval with an exchange rate alone cannot support a net result. An uploaded plan cannot assert its own verification. Ranks-only mode uses no fees, trade simulations or labels. Select a single engine or the following local grid under Multi-strategy.

| CLI option | Variants with eight engines |
| --- | --- |
| --combinations single | Eight separate engines |
| --combinations equal | 255 non-empty subsets with equal percentile weights |
| --combinations weighted | The subsets plus 56 ordered 2:1 pairs |

Each trial uses one chosen --lookback and --horizon. One unavailable component suppresses its combination. No automatic grid runs at startup. The latest development-session panel excludes holdout data. Votes count dependent picks. Forecast reliability tables use only matured walk-forward forecasts. Brier score is mean squared probability error against a positive net outcome. The first threshold is 30 disjoint past observations, not a guarantee of reliability. Never choose a production strategy using its best in-sample rank alone.

### Paper execution

The historical blotter replays recorded trades. The forward desk is separate and requires a completed trial. Use a fresh daily raw NSE equity CSV with columns timestamp, symbol, open, high, low, close, volume, available_at, source. The file must cover a full lookback plus the latest completed session, all strictly after the end of the original dataset, including its holdout. Use the original basket or dated Nifty 200 roster. Upload dated features for the new snapshot when necessary. Forward scoring does not refit or deploy the ML engine. The app checks identifiers and timing but cannot authenticate user-uploaded prices.

Select a verified NSE calendar, then rank after 16:00 IST with enough future sessions for the chosen horizon. The default calendar only covers 2026. Queue a simulated buy before the next session. Later upload fresh observed raw daily bars for the scheduled open and exit close, then reconcile. Reconciliation requires volume, availability and actual prices for all due orders. A missing verified cost leaves the observation recorded with net P&L blank. All orders are simulated and require manual data refresh. No broker order is submitted.

Run the additional protocol tests with workstation/.venv/bin/python -m unittest workstation.tests.test_continuation -v. They use temporary fixtures and never start a sweep.

## F10 Portfolio · shared paper account

Use a completed assumed-current equity scan ID. Stop other catalog writers before loading data. The command checks the source revision, reuses the development calendar, lookback, horizon, fees and roster, and leaves the original signals and daily follower alone. It creates a separate strategy with its own quantities. It never selects winners from the original trial returns.

```bash
bash start-quantdesk.sh portfolio --list
bash start-quantdesk.sh portfolio --source SCAN_ID --capital 1000000 --positions 10 --plan
bash start-quantdesk.sh portfolio --source SCAN_ID --capital 1000000 --positions 10 --run
bash start-quantdesk.sh portfolio --resume PORTFOLIO_ID --run
bash start-quantdesk.sh portfolio --show PORTFOLIO_ID
```

Replace the uppercase IDs. Only --run simulates. Ctrl+C pauses at the last committed session. Each session, pending orders, open positions, rolling evidence and closed trades commit together in portfolio.sqlite. Changed data, release inputs or replay code require a new account. Reopen F10 → Portfolio to view NAV, drawdown, costs, reasons for waiting and the full JSON download. This account ends at the development cutoff. The separate scanner follower does not trade it.

### Decision and accounting rules

- Every H sessions, rank stocks with complete lookback windows by mean percentile of volatility-scaled momentum, low volatility and five-session reversal after subtracting estimated market beta times equal-weight market returns. Add eligible dated factors only with at least 80% coverage, enough names and variation. Unknown optional values receive neutral ranks. Known sectors get at most ceil(0.30 × slots) names.
- Each order targets the minimum of 98% of NAV divided by slots, 0.5% of NAV divided by twice daily volatility times sqrt(H), and 0.1% of median daily traded value. Round down to whole shares. This volatility budget cannot bound realized losses.
- Keep a parallel record of hypothetical basket gross returns even while waiting in cash. Require at least half the eligible stocks above their lookback prices and 30 prior non-overlapping valid baskets under the same breadth and factor set. Use at most 60. Exclude the basket maturing today until next rebalance. Skip baskets with no fills or missing exits. Partial fills contribute only filled exposure.
- Enter only when mean gross return minus 1.645 × sample standard deviation / sqrt(n) exceeds the most expensive planned order's estimated round-trip cost rate plus 0.05 percentage points. This is a screening heuristic. Serial dependence and changing regimes can invalidate a nominal confidence interpretation.
- Submit fixed quantities for the next open with a 1% upside price limit. Reject unaffordable orders. Daily volume is an ex-post feasibility veto, with no resizing. Daily bars cannot confirm auction liquidity. Charge each side including modeled slippage once. Sell at the Hth session close. Retry missing exits and block new exposure while unresolved. NAV uses cash plus marked holdings. Stale marks and open positions must be reviewed. Cash earns zero.
- Treat all results as exploratory. Current fees are assumed throughout. Today's constituents can introduce survivorship bias. Adjusted prices may distort shares and costs. The account does not reconcile corporate actions independently.

### Data coverage

The plan reports source variant dependencies. A single portfolio does not rerun the combination grid. Daily factor records join by instrument and symbol at receipt time. Use --features /path/to/releases.csv for additional dated inputs with columns `symbol,available_at,source,sector,fundamental,macro`. Use unique symbol/release pairs, actual publication timestamps, consistent factor definitions and verifiable sources. Blanks retain prior observations. The last known value persists until superseded. Review stale releases. An absent sector or filing history cannot be inferred from today's metadata.

Optional --scheduled-macro conditions evidence on the sign of the trailing 20-observation ICE US Dollar Index change when no stock-level macro factor is active. It uses the local reconstructed closing schedule, up to seven calendar days stale, evaluated by 16:00 IST. Historical fetches may contain revisions. This option cannot certify original vintages or unlock the scanner's missing company factors.

## F10 → Nifty 50 & Gold

This is an isolated research database. Existing strategies, scanner databases, daily jobs and non-focus assets are unchanged. Run from the repository root with the existing catalog.duckdb and market snapshots. Close the catalog writer before rebuilding.

```bash
bash start-quantdesk.sh focus
bash start-quantdesk.sh focus --day 2026-09-30 --export nifty-sep30.json
bash start-quantdesk.sh focus --asset gold --day 2026-12-08 --export gold-dec08.json
bash start-quantdesk.sh focus --build
bash start-quantdesk.sh focus --sync --older-prices
bash start-quantdesk.sh focus --index-archive
```

- With no options, inspect coverage. The default date follows the last index session. Exports create a new JSON file. GET /api/focus?day=2025-01-06&asset=nifty50 returns the same dated report. Asset gold keeps vendor, COMEX, MCX contracts, monthly gold and occasional INR quotes separate.
- --build uses the local focus_sources directory and current catalog. --sync downloads public mirrors into staging, with optional --older-prices for vendor archives. --index-archive attempts public NSE price-index levels from launch through 2007. Availability and endpoint formats can change. Index levels alone cannot recover weights. Use --build after local data updates. No automated trading, daily sync or paid subscription is started.
- Public source paths and file hashes are in the sources table. m.csv is filtered to Nifty 50. The aditya-jha reconstruction uses inclusive starts and exclusive exits from 2014. Tickers may be normalized to recent names. BKKB20 historical lists are isolated in early_audit because of date and count conflicts. The prathmeshgupta monthly fund proxy stays in proxy. It is never forward-filled into daily weights. Known temporary spin-offs are shown separately with NSE notice links. No inference of a delisting from an index exit.
- For authorized historical EOD files, normalize headers to `day,symbol,isin,weight_pct,available_at,source` and run `bash start-quantdesk.sh focus --eod FILE.csv`. Use ISO dates, offset-aware release timestamps and percentages. Import only standard 50-security dates with documented source. A batch must sum to 100% within 0.05 percentage points on every date, with unique ISINs and symbols. Repeated dates are rejected. Exceptional constituent counts need reconciliation. Imports override reconstruction only on the exact date and remain unverified. NSE offers constituent data at https://www.niftyindices.com/offerings/data-subscription.
- In focus.duckdb join panel and idx by day. Stock prices use symbol matches for reconstructed lists and require matching ISIN on imported days. Check origin and instrument changes. Vendor adjustments differ across files. Missing closes remain null. Stock counts alone cannot certify identity or survivorship. delivery_available and event records must be checked separately before predictive use.
- session_factors is an exploratory as-of view by observation day. received_factors filters that view to documented receipts by 16:00 IST and can omit late updates. Neither is a certified vintage database. A series with no trustworthy timestamp remains reference only. Check age_days, especially across the rainfall archive gap. Crop production sums nonmissing records by crop year and unit. June 30 is a period label, never a release timestamp. The crop change is relative to the previous observation. Trailing z uses 5 to 10 earlier observations in the same calendar month. Climate and solar series are hypotheses only.
- The active private database and downloaded data are outside Git. On a separate machine the original local catalog and snapshots are prerequisites. Verify data source permissions before redistribution.

### Optional research archives in Discovery → Nifty 50 & Gold

```bash
bash start-quantdesk.sh focus --supplement
bash start-quantdesk.sh focus --day 2008-01-31 --export jan08.json
# If the AMP4010 download times out, import its original wide DATE CSV locally
bash start-quantdesk.sh focus --anchor-file ~/Downloads/weights.csv
```

Use --sync --supplement together on first setup with a populated market catalog. --build reads cached files offline. A failed fetch retains the existing file where available. Check anchor_history.weighted and the source hashes after refresh. The hashes identify cached inputs, including normalized NOAA and FRED extracts.

Historical snapshots show the most recent archive observation within 40 calendar days. The vishalvx CSV has binary membership flags. AMP4010 sectors are static and its summary checks first/last dates and counts. The archives may share sources. Reconstructed observations and percentage files have no verified release time. Price drift requires an actual percentage anchor, both dates in the index calendar, the same 50 symbols, stable instrument IDs and price sources, all closes and no recorded ex-events or special lines across the window. It assumes unchanged shares and float. It cannot detect unrecorded events. Never use these estimates as official EOD weights.

Search linked observations for ONI (dated at the end of its three-month window), IOD_DMI, US10Y_REAL, RATIO_GOLD_BRENT (same-day futures/spot), RAIN or CROP/ICRISAT. The district_crops table retains district-year measures. State rice and wheat sums cover reporting districts only. December dates mark year buckets, not release dates. GOLD_HISTORICAL_ANNUAL collapses repeated early prices. All supplements are reference only and excluded from received_factors.

### NSE issuer data

Inspect the local ledger with `bash start-quantdesk.sh issuers`. On a new checkout with the focus catalog initialized, run `bash start-quantdesk.sh issuers --sync` for historical exchange announcements, quarterly disclosures, shareholding reports and missing raw session prices. The launcher subsequently checks recent issuer releases. See [coverage and limitations](workstation/DATA_ARCHITECTURE.md). The data is local and excluded from Git.

### Discovery → Intelligence

Select TITAN and a market date for the dossier. Choose a chart point to inspect its evidence. To inspect index review notices choose NIFTY50_IDX. Saving a hypothesis is separate from running an estimate. The [research controls and scope](workstation/DATA_ARCHITECTURE.md) explain the cutoff, receipt history and exploratory placebo diagnostics.
