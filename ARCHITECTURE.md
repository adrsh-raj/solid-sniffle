# Research and trading architecture

The two original design documents in docs/design define the project. Upstox is the selected market-data provider wherever a source document discusses provider candidates. Research, trading and governance have independent responsibilities.

Daily close observations produce cross-sectional scores on securities eligible at the decision time. Weekly portfolio construction compares expected returns with current holdings, risk and dated trading costs. An independent risk gate approves, reduces or rejects each proposed change. Approved intents pass to a common broker interface for replay and paper. Fills update holdings and cash, which feed the next decision.

| Milestone | Package under src/quantdesk | Acceptance evidence |
|---|---|---|
| M1 Data | data, universe | Immutable source receipts, effective and availability timestamps, reproducible fingerprints, verified exchange calendar, historical members including exits, dated sectors and corporate actions. Prove future observations are inaccessible and known splits and bonuses reconcile. |
| M2 Backtester | research, labels | One decision clock, executable next-open prices, liquidity limits and date-effective costs. Reproduce a hand-computed trade to the paisa. |
| M3 Alpha baselines | features, alpha | Compare equal weight, index, momentum, reversal, quality and low volatility. Record hypotheses, all trials, seeds, net returns, IC, turnover, drawdown and normal/stressed costs. |
| M4 Sector layer | universe, research | Evaluate the shared model within sector first. Accept a sector-specific feature only on incremental out-of-sample evidence. |
| M5 Combination | combine, risk_model, portfolio | Shrink covariance and correlated signal weights. Compare combined risk-adjusted net performance with the strongest individual signal on frozen folds. |
| M6 Risk gate | riskgate | Independent veto, rejection reasons, cash and concentration limits, stale-data and duplicate-intent tests. |
| M7 Replay and paper | execution | Shared strategy path, partial fills, unknown order outcomes, broker reconciliation and explained paper/backtest divergence. |
| M8 Governance | attribution, governance | Daily signal, sizing, costs and slippage reconcile to net P&L. Written promotion, reduction and retirement thresholds. |
| M9 Optional live | execution, governance | Separate human authorization, tested halt, operational and regulatory review after earlier gates. |

## Interfaces and evidence

A PITView binds each read to an as-of instant. Alpha.score receives that view and the dated universe. PortfolioBuilder.targets takes scores, holdings, cash, risk, costs and constraints. RiskGate.check records its verdict before Broker.submit. Broker.fills supplies execution evidence independently of submission acknowledgements.

Validation uses chronological folds, purges overlapping labels, applies an embargo and reserves a final holdout. Trial counts accompany performance estimates. Capital limits, loss tolerance and costs require approved dated configuration before execution.

## Current checkpoint

The first M1 component checks archived Upstox daily OHLCV data and receipt-time visibility. Historical index composition, sector coverage, exchange-calendar completeness, adjustment testing and licensing evidence are open. Upstox candle history alone does not supply this reference history.
