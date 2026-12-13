# QuantDesk • F9 research and F10 discovery

Linux, Python 3.11 with venv. Run from the existing solid-sniffle directory. A checkout needs Node.js and npm for the initial UI build.

```bash
bash start-quantdesk.sh
```

Open http://127.0.0.1:8767. Initial setup needs internet for Python dependencies. The launcher rebuilds missing or outdated UI assets. The launcher disables automatic data catch-up by default. It starts no trial. OpenAPI is at /docs. Use a separate port with PORT=8768 if needed.

The ZIP contains code and built UI. It excludes private datasets, credentials, model weights, replays and the virtual environment. From an existing checkout, use its original directory for snapshots with relative paths. In a fresh directory, import real data or configure QUANTDESK_HOME to reference a compatible catalog with resolvable paths. Back up that catalog before opening it with new code. Avoid concurrent DuckDB writers from separate processes.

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
- Nifty 50, 100, 200 and 500 require complete snapshot IDs in one equity dataset. A partial match blocks that option. Even with full ID coverage, a later IPO or unavailable bar can make a security ineligible on a particular date. The scanner reports the eligible count for the processed session. **Ranks only** and **Snapshot** are fixed for this exploratory view. Do not interpret results as historical index performance. Current constituents carry survivorship bias.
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

The default CLI mode without --signals-only requests verified delivery and can fit a walk-forward ridge model. The --snapshot flag explicitly selects a fixed, potentially survivor-biased basket. Nifty 200 requires exactly 200 eligible dated members per session. Ctrl+C pauses a CLI trial. Resume checks input, tariff and code revision. The scanner saves one decision session per SQLite transaction under QUANTDESK_HOME/discovery.sqlite. The default root is private-data/workstation. The historical blotter tracks independent replay signals. Forward paper tickets use new observed bars. No broker orders, live fills or portfolio-level netting.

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
