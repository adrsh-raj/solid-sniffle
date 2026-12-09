# Quantdesk

## QuantDesk research workstation

Run `make workstation` and open http://127.0.0.1:8767. The workstation provides:
- **Multi-year Data Layer** (`workstation/data_layer`): CSV/Parquet importer, Upstox historical primary feed + optional historical Kite adapter, DuckDB catalog & PIT `available_at` as-of queries, multi-year NSE calendar registry, 19-sector Indian taxonomy, capability matrix, deterministic synthetic generator.
- **Engine & Cost Model** (`workstation/engine`): Parity-verified event & vectorised execution (next-open fills, partial-fill ADV participation, lot rounding, Decimal/paise NAV reconciliation), versioned India statutory cost schedules (`VERIFIED_HISTORICAL` / `USER_CONFIGURED` / `ILLUSTRATIVE`), capacity curves, Section 13 metrics.
- **Signal Research Lab** (`workstation/research_lab`) & **20 Original Strategies** (`S01`–`S20` in `workstation/signals`, documented in `docs/strategies/S01.md`..`S20.md`): Spearman IC/ICIR/HAC/decay/quantiles, single-asset TS diagnostics, train-only orthogonalisation & 7 walk-forward combiners.
- **Portfolio & Independent Risk** (`workstation/portfolio`, `workstation/risk`): 7 optimisers (incl. `cvxpy` Shrinkage MVO, Black-Litterman, Cost-Aware w/ shadow prices & executable lot rounding), Barra factor risk model (`Sigma = B F B^T + D`), Brinson/factor/cost attribution, independent risk gate, drawdown hysteresis ladder, Historical/CF/EVT VaR & stress suite.
- **Validation, Comparison & IC Governance** (`workstation/validation`, `workstation/comparison`, `workstation/ic`): PSR/DSR/MinTRL, CSCV PBO, purged/embargoed CV & CPCV, walk-forward, locked final holdout, Monte Carlo & placebos, shared-capital netted combination explorer + Pareto, hash-locked pre-registration, 100-pt scorecard w/ hard integrity gates, PAPER-ONLY stage promotion, HTML/PDF IC memos.
- **Bloomberg-Style Institutional Terminal UI** (`workstation/frontend`): Command bar (`Ctrl+K`: `BT`, `IC`, `OPT`, `WF`, `CMP`, `RISK`, `DOSSIER`, `MEMO`), `F1–F8` dockable panels, ECharts candlesticks + trade markers, virtualized blotter, persistent workspaces, Lakh/Crore formatting, CSV/SVG/PNG/JSON/HTML/PDF exports.

Additional guides: [Validation framework](docs/validation.md), [IC governance process](docs/ic_process.md), [Adding a strategy](docs/adding_a_strategy.md), [Honest limitations](docs/limitations.md), and [Workstation architecture](workstation/README.md).


Quantdesk is an Indian multi-asset research platform under development. The runnable mandate is long-only Nifty 200 equities with weekly rebalancing. The architecture also covers individual equities, industry and custom groups, MCX commodity contracts and NSE currency derivatives. Upstox supplies supported price feeds. The architecture lists the exchange and benchmark sources for each segment.

- [Multi-strategy peer study, real-data acceptance and results](data/peer-pods.md)
- [Real-market replay and archive acceptance command](data/market-replay.md)
- [Architecture and acceptance milestones](ARCHITECTURE.md)
- [Quant strategy design brief](docs/design/Astra_Design_Brief_Quant_Strategy.pdf)
- [Hedge fund system design guide](docs/design/Astra_Hedge_Fund_System_Design_Guide.pdf)
- [Research mandate](configs/mandate.toml)

## First data-layer check

Requires Python 3.11 or newer; the initial module uses only the standard library.

    PYTHONPATH=src python -m unittest discover -s tests -v

To inspect an Upstox daily response saved outside Git, supply the time the response was received, including a UTC offset:

    PYTHONPATH=src python -m quantdesk.data.upstox response.json --received-at 2026-12-06T12:00:00+05:30

The command reports observed sessions, duplicate checks and a source fingerprint. A later historical download establishes its own receipt time; historical decision-time availability needs separate evidence.

## Design brief sections 1 and 2

Run a fresh, offline rehearsal from the repository root. The demo creates an explicitly synthetic 255-session calendar, dated membership changes, a split and a dividend using the Upstox response format.

    export PYTHONPATH=src
    python -m quantdesk.demo private-data/rehearsal
    python -m quantdesk.research private-data/rehearsal/manifest.json --registry private-data/trials.sqlite > private-data/report.json

For actual market data, set UPSTOX_ACCESS_TOKEN in the server environment and capture an equity's completed daily candles. The command prints a receipt for the immutable raw archive.

    python -m quantdesk.data.capture INE009A01021 2025-01-02 2025-01-08 private-data/receipts

A research bundle contains provider, kind (historical or synthetic), ordered sessions, calendar_source and archives. Each archive receipt includes id, relative file, sha256, received_at and a reference mapping keyed by session. Each reference row needs member (boolean), sector, shares_per_old (1 for no split/bonus), cash_per_old (cash per old share), available_at, source and action_source. Supply evidence-backed daily membership, classifications and action terms, including exits. Run the same research command with that bundle. A backfill fetched today cannot establish that its contents were available at an earlier decision. The demo generator is an executable schema example.

### Implemented gates

| Stage | Executable evidence |
|---|---|
| Hypothesis | Configured mechanism, counterparty and falsifier required before trial registration. |
| Data | Digests checked on read. The as-of view filters observations and rejects future requests. The historical bundle needs 200 declared members per supplied session. |
| Signal | Cross-sectional ranks of sector-relative momentum and low volatility. Weekly decision dates follow the supplied calendar. Sector and year rank IC use forward economic returns with estimated costs. |
| Backtest | Whole-share next-open entries, partial sizing by trailing volume, weekly liquidations, split and cash-distribution accounting, integer-paisa cash reconciliation. |
| Validation | Expanding historical folds, purge by label exit, additional embargo, one final holdout per dataset fingerprint and registry. Every configured blend and both controls count toward the Bonferroni-adjusted paired sign test. |
| Portfolio | Compare blended scores to momentum-only and low-volatility-only under identical assumptions. Scale by volatility and impose position, sector, cash and turnover budgets. |
| Execution | Paper cohorts apply dated fees, spreads and square-root impact. Fill records explain allowed quantity and modelled cost. Under insufficient exit liquidity the simulator rejects the study. |
| Independent risk | A separate module checks halt, duplicate, participation, exposure, weekly-mark drawdown, historical portfolio VaR and volatility. Alpha has no broker interface. |
| Monitoring and governance | Reports contain chronological results, gross/cost/net attribution and gate outcomes. Independent paper statements are required to assess realised cost divergence. |

For statement reconciliation, provide CSV fields decision,entry,exit,config,source,gross_paise,cost_paise,net_paise. The config value is the report's code-and-configuration fingerprint. Each statement must refer to independently recorded economic results for the same strategy clock.

    python -m quantdesk.governance private-data/report.json private-data/paper.csv --max-cost-gap-paise 0 --max-tracking-error-paise 0

Select review tolerances before looking at paper results. Synthetic inputs always produce FIXTURE_ONLY. A passing historical study can enter SHADOW_REVIEW; a paper discrepancy beyond tolerance triggers RETIRE_OR_REVIEW. Human review is required for promotion.

### Scope and evidence limits

The original prototype is available at its historical repository only. This project has no live-order adapter. The illustrative cost configuration is not an Indian statutory fee schedule. Weekly cohorts liquidate and re-enter; actual retained-position netting, daily drawdown monitoring, circuit/locked-market fills, rights issues, demergers and production execution require further work. Use only archives with a verified basis compatible with the split/dividend accounting. No fundamental strategy is included. A new manifest or registry can represent a new study, so controlling final holdout reuse across users requires operational governance. The paired sign test assumes independent weekly signs. An independent forward paper ledger and a provenance-verified historical Nifty 200 bundle are still needed for real-world acceptance.
