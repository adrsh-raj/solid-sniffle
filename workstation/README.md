# QuantDesk local research workstation

## Start

From the repository root, run `make workstation` with Python 3.11, GNU Make, Node 22.12+ and npm installed. The first build downloads dependencies. After installation the same command serves the bundled UI and API offline at http://127.0.0.1:8767. Stop with Ctrl+C. The existing results terminal uses a separate port. Run `make workstation-test` for the Python acceptance suite.

Pick a dataset and symbol, choose fast and slow windows, set starting capital and press **Run backtest**. Startup lists real datasets. On a fresh installation, open Fetch from Upstox to load your first dataset. Choose **Import CSV / Parquet** to drop a file, preview its first record, map columns and declare its adjustment status. One file can contain multiple symbols. Timestamps without an offset are interpreted in IST. One symbol should have one consistent bar interval. Adjusted and raw source files can be imported as distinct snapshots. Vendor adjustments describe the input series. An exchange holiday calendar and corporate-action reconstruction are pending.

To import the saved daily Upstox candles, stop the workstation and run this once from the repository root. The import reads SQLite receipts offline, verifies their digests, collapses identical overlapping bars and rejects conflicting bars.

```sh
workstation/.venv/bin/python -m workstation.history upstox private-data/market-replay.sqlite
make workstation
```

An optional historical-only Kite client accepts an instrument token, symbol, interval and dates. Set KITE_API_KEY and KITE_ACCESS_TOKEN in the environment. Example invocation with Infosys (check instrument identifiers against your dated master):

```sh
workstation/.venv/bin/python -m workstation.history kite 408065 INFY day 2025-01-01 2025-01-31
```

It uses inclusive non-overlapping calendar chunks, sleeps between outbound requests, retries transport errors, 429 and 5xx, and caches completed historical chunks locally. Run one downloader per credential. Local snapshots do not require credentials. Protocol reference: https://kite.trade/docs/connect/v3/historical/

## Architecture

```mermaid
flowchart TD
  Files[CSV / Parquet] --> Import[Map columns and validate]
  Receipts[Upstox cache / Kite history] --> Import
  Import --> Dataset[Hashed Parquet snapshot]
  Dataset --> Signals[MA signals at close]
  Signals --> Engine[Next-open execution]
  Engine --> Ledger[Cash, shares, fills and bar ledger]
  Ledger --> Store[DuckDB runs and trials]
  Store --> UI[React terminal]
  UI --> API[FastAPI run request]
  API --> Signals
```

| Path | Responsibility |
|---|---|
| workstation/data.py | Normalisation, quality checks, content hashing and catalog |
| workstation/history.py | Optional historical-data adapters |
| workstation/strategies/ | Strategy class and validated parameter schema |
| workstation/engine/ | Execution clock, fills, cash accounting and metric derivation |
| workstation/api.py | Local import, run, cache and export APIs. OpenAPI at /docs |
| workstation/frontend/ | React, TypeScript, Zustand, TanStack Table/Virtual, ECharts and Tailwind |
| workstation/tests/ | Hand-calculated accounting, next-open timing, engine parity, import and cache regressions |
| private-data/workstation/ | Parquet snapshots, DuckDB catalog and cached downloads; override with QUANTDESK_HOME |

## Write a strategy

See strategies/ma.py. Define a class with a name, version, validated Pydantic parameter schema and a signal method. The M1 MA implementation returns fast average, slow average and a long/cash target indexed like the input. Each target uses data through that bar. The execution engine consumes it at the next open. A new strategy currently needs explicit registration in the API and an engine adapter for its indicators. User-file discovery and isolated execution are scheduled after M1.

## Reproduce a run

The JSON export contains parameters, dataset and engine hashes, capital, execution assumptions, every input OHLCV bar, indicators, targets, cash, shares, fills and per-bar equity. Event mode computes indicators incrementally. Vectorised mode computes rolling windows on the full series. Both share next-open execution and deterministic integer sizing. BUY uses available cash, SELL closes the position, zero-volume bars skip fills, and the final open position is marked at its closing price. The trial counter includes repeated successful run requests, including cache hits. A hand-check fixture starts at 100, buys eight at 12, sells at 9 and finishes at 76.

## Scope and milestone gates

M1 supports a single long/cash equity symbol per run. The four headline metrics are gross total return, gross P&L, close-to-close maximum drawdown and fraction of bars invested. Costs are zero, fills assume sufficient liquidity on positive-volume bars, and fractional shares and forced final liquidation are excluded. Calendar diagnostics flag missing weekdays and weekend rows. Exchange holidays, survivorship, corporate actions, actual availability timestamps, fill capacity and future-revised imports require independent verification. The research terminal has no broker order routes.

M2 covers Indian fees, slippage, partial fills, derivatives accounting and risk controls. M3 covers independent holdout, multiple testing and validation. M4 covers multi-strategy runs, combinations and side-by-side comparison. M5 covers the dockable terminal, command bar and remaining exports. Background queues, isolated strategy loading, verified actions and session calendars remain backlog items. A negative or positive historical result alone does not establish an investable edge.

### Corporate actions in M1

On raw bars optionally map `share_multiplier` (new shares per old share, e.g. 2 for a 1:1 bonus) and `dividend` (rupees per old share). Put the event on the first ex-date bar. Empty events default to 1 and 0. The run toggle applies a forward-only total-return signal series and updates held shares before the ex-date open. Order prices remain raw. For research, cash dividends are credited on the ex-date and fractional entitlements are valued at that open. The actions table shows the exact cash and share change. The untoggled diagnostic ignores the action economically. Supplying a complete, correctly dated ledger is the importer's responsibility.

For a trading-session check supply a calendar CSV with a `date` column (YYYY-MM-DD) spanning the bars. Its hash participates in dataset identity. The quality report counts missing sessions and off-calendar sessions per symbol. Without a supplied calendar only the weekday screen is available. Intraday timestamp completeness and calendar provenance require separate checks.

### Upstox in the workstation

Choose a constituent basket, load its catalog, optionally filter by industry or symbol, set completed dates and fetch daily candles. Index levels use a separate selector. For commodity or currency futures select the listed contract and expiry. These are active-contract history and index observations. The M1 execution model assumes cash equities. The local token saved with `python3 results.py --save-token` is reused on the server. Exact-range receipts are shared with the original replay tool. Empty instruments are listed individually. Current membership is dated at retrieval, including when candles are older. Dataset provenance manifests are saved beneath the workstation data directory.

### Basket and strategy comparison

The backtest defaults to every symbol in the active dataset. A single symbol can also be selected. Each checked strategy runs independently on the same starting capital and input snapshot. In basket mode each stock starts with an equal cash allocation, trades integer shares and retains its own proceeds. At missing timestamps its last valuation carries forward. Before its first bar it holds cash. The basket ledger sums those allocations over the union of timestamps. Exposure measures the fraction of timestamps with any open position. Use the comparison rows to switch strategies and the stock contributions table to open the saved fill-level run.

MA crossover compares fast and slow moving averages. Channel breakout enters above the previous slow-window maximum close and exits below the previous fast-window minimum close. Channel reversal enters below that fast minimum and exits above the slow maximum. Both channels wait for the slow lookback and carry their target between triggers. All three consume completed closes and execute using the same next-open simulator. The comparison reports gross results and fill counts, including stocks with zero fills.
