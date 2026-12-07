# Weekly peer hypotheses

Run from the repository root with Python 3.11+. Keep the same registry to reproduce a study. The downloader pins the six full public CSV files to a source revision and verifies each Git blob. Provide an existing directory of those same original files with --files for offline use.

    python3 -m venv .venv
    .venv/bin/python -m pip install -r requirements-pods.txt
    PYTHONPATH=src .venv/bin/python -m quantdesk.pods > peer-pods.json
    PYTHONPATH=src .venv/bin/python tests/market/check_pods.py

## Research question

Among three private banks and three IT services companies, do persistent intraday buying, one-session reversal or low intraday volatility predict the next observed session's open-to-close return? Each score uses only the twenty observed sessions ending on Friday. Friday holidays skip a decision. The fixed research basket was selected retrospectively. Its peer labels are analyst definitions. These files establish historical prices but have no contemporaneous receipt timestamps. The study cannot certify point-in-time Nifty 200 membership, corporate filings or exchange calendar completeness. Use the existing Upstox market replay command for broker-backed price diagnostics.

## Decisions and responsibilities

| Function | Decision or evidence |
|---|---|
| Data engineering | peer_archive validates pinned checksums, matching session coverage, OHLC and positive volumes. Raw bytes and receipt times stay in private SQLite. |
| Research | pod_math takes an already truncated return window. The three economic mechanisms, counterparties, fixed forecast scale, horizon and rejection criteria are in configs/pods.toml. Scores are standardised within each peer group. Global momentum provides an unconstrained-score comparison. Sector caps and the long-only mandate still apply to its portfolio. |
| Portfolio management | The optimiser trades expected return against shrunk covariance risk and estimated linear round-trip costs. It uses cash as the starting holding because each cohort exits the same session. Volatility, fractional-Kelly and position limits cap target sizes. The mapping from scores to expected returns is an assumption. |
| Multi-strategy allocation | Shadow books supply chronological realised sleeve returns. Positive risk budgets use shrunk covariance and shrink again toward equal capital; the last completed week is embargoed before fitting. The 2021 period freezes the learned allocation. Warmup uses equal budgets. Halted sleeves release their budget to cash. Aggregate targets are executed once per name. |
| Risk | riskgate checks cash, name, sector, gross, liquidity, turnover, drawdown, VaR and volatility before booking exposure. Each research book has its own high-water mark. The combined book also has its own veto. |
| Execution | pod_execution records requested and modelled quantities, reductions, marks and fees. Square-root impact depends on volatility and order size relative to trailing average volume. Opening and closing prices are historical benchmarks. The auction-depth and queue evidence needed to verify actual fills is unavailable. |
| Operations and review | pod_review independently recomputes cash and P&L from each ledger line. The report includes both forecast targets and executed exposure. A completed study locks its holdout in the local registry. The configuration and code digest identify the run. This provides logical role separation in a research process; deployment-level access control is outstanding. |
| Compliance and promotion | The executable has no live-order interface. Licence review, forward-paper reconciliation, independent human approval and fresh market evidence are prerequisites for deployment. A retrospective research review allocates zero live capital. |

## What the measurements mean

Development uses 2019–2020; held-out decisions use 2021. Normal and doubled assumed costs run through separate books and can trigger different halt dates. Weekly Sharpe uses net returns and the configured risk-free assumption. Deflated Sharpe uses per-period Sharpe dispersion across the six tested books, skewness and raw kurtosis. Correlated trials and serial dependence limit this approximation. Undefined correlations and Sharpe ratios are null. Reports include gross and net paise, turnover, gross-exposure-weighted sector averages, beta to the equal-weight peer basket, and rank IC by peer group, year and volatility regime. Monthly reviews include trailing held-out correlations and effective sleeve dimensions. That dimension is a diversification diagnostic, not independent time-series breadth for a return forecast.

Capacity scales the realised trade mix with a square-root impact charge until gross edge is exhausted, subject to trailing participation. Its unit is starting INR capital. It is a scenario estimate and requires fill calibration. The firm-level sector caps allow positive sector exposure. A long-only basket cannot claim zero net exposure to each sector.

## Acceptance and open evidence

Run the real-archive check to verify exact cached reproduction, past-decision invariance when later real sessions are removed, cash reconciliation and the holdout lock. See the accompanying peer-study-results.json for the accepted run's aggregate results. M1 remains incomplete for historical index membership and first-known corporate actions. M3 quality requires dated filings; the peer basket is the available benchmark and index-relative performance is outstanding. M5 requires better held-out performance than the best single model. M7 requires independently collected forward broker observations and implementation shortfall. M8 promotion requires human review, and M9 remains closed.
