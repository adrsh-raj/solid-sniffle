# Research and trading architecture

The two original design documents in docs/design define the project. Upstox is the selected market-data provider wherever a source document discusses provider candidates. Research, trading and governance have independent responsibilities.

The initial equity mandate uses the following workflow. Daily close observations produce cross-sectional scores on securities eligible at the decision time. Weekly portfolio construction compares expected returns with current holdings, risk and dated trading costs. An independent risk gate approves, reduces or rejects each proposed change. Approved intents pass to a common broker interface for replay and paper. Fills update holdings and cash, which feed the next decision.

## Multi-asset research scope

A study selects an exchange segment, a dated universe, optional groups and a strategy. Nifty 200 is the first equity universe. An individual equity, an industry across all covered equities, a user-defined basket, a commodity family or a currency pair can each define another study. Intersect explicit filters and deduplicate instruments. Save the resolved list, selection rules and source revisions with the run. The number 200 is a validation rule for the Nifty 200 feed only.

| Research selection | Identity and grouping | Sources and required observations |
|---|---|---|
| NSE cash equities and indices | Equity by exchange and ISIN. Index by publisher and index ID. Track membership intervals, including exits. Store macro sector, sector, industry and basic industry with the taxonomy version. | [Upstox instruments](https://upstox.com/developer/api-documentation/instruments/) and [candles](https://upstox.com/developer/api-documentation/v3/get-historical-candle-data/), [corporate actions](https://upstox.com/developer/api-documentation/get-corporate-actions/), [Nifty 200](https://www.niftyindices.com/indices/equity/broad-based-indices/nifty-200), [historical constituent subscription](https://www.niftyindices.com/offerings/data-subscription) and [NSE classification](https://www.nseindia.com/static/products-services/industry-classification). Keep price and total-return benchmarks distinct. |
| Groups spanning instruments | Version named baskets such as IT exporters, bullion or INR pairs. Store owner or publisher, group type, members, optional weights, effective interval and first-known time. Allow overlapping memberships. | Exchange classifications and dated filings support published labels. User group definitions are local inputs with version history. Business-group affiliation needs separate dated evidence before inclusion. |
| MCX commodity derivatives | Select family, underlying, product variant and expiry, for example bullion → gold → GOLD or GOLDM. Each listed contract has its own key, quotation unit, lot, tick, expiry, tender period and settlement terms. | [MCX contract listings and history](https://www.mcxindia.com/market-data/contractavailablefortrading), product specifications and circulars, [MCX historical data](https://www.mcxindia.com/market-data/historical-data) and Upstox quotes where supported. Verify contract-level settlement, volume and open interest coverage for the requested dates. |
| NSE currency derivatives | Select pair and listed contract, for example USDINR or JPYINR futures by expiry. Record base and quote currency, quotation basis, settlement currency and exchange multiplier. | [NSE INR-pair specifications](https://www.nseindia.com/static/products-services/currency-derivatives-contract-specification-inr), dated exchange contract files and settlement reports, and Upstox where the segment is available. Use [FBIL](https://www.fbil.org.in/) reference rates for comparison or where the contract specifies them for settlement. Fills require executable contract prices. |

### Data acquisition and coverage

Resolve provider keys from dated instrument masters. Store immutable raw responses with provider, request range, receipt time and digest. Key normalized bars by instrument, interval and exchange session. Record event time, first-known time, provenance, adjustment basis and coverage gaps. Cache by instrument and range, fetch missing intervals within provider limits and retain the last valid receipt on failure. Use [Upstox Market Feed V3](https://upstox.com/developer/api-documentation/v3/get-market-data-feed/) for prospective quotes. Record feed gaps and stale prices per instrument.

Check history, entitlement and permitted use for each segment before starting a study. [Upstox expiry discovery](https://upstox.com/developer/api-documentation/get-expiries/) documents a limitation for MCX. For older contracts use dated exchange records or licensed archives and verify coverage down to the contract and field. An aggregate commodity turnover report cannot establish execution prices. Unavailable required history produces an explicit incomplete-coverage result.

### Cross-asset backtest and paper acceptance

1. Resolve the universe and tradable contract as of each decision time. Use each venue's session calendar, holidays and publication clock. An evening MCX close becomes visible only after it occurs.
2. Define a futures roll rule before testing. Use a continuous series only for signals and retain the mapping to raw contracts. Book the old-contract exit and new-contract entry separately, with spreads and costs on both legs. Respect tender and delivery cutoffs for each product.
3. Size positions in whole lots. Convert quote moves through the dated quotation basis and lot multiplier, mark futures to daily settlement, reserve margin and reconcile cash in INR. At portfolio level cap concentration by underlying, group, currency and segment; a closed market's stale quote must not authorize a new fill.
4. Accept a segment after a hand-calculated one-tick P&L matches the ledger and a two-expiry replay reconciles costs, margin and settlement. Include a gold product variant, a JPY quotation-basis case, an exchange holiday, overlapping groups and a missing archive test. Require separate models for option premiums, exercise and settlement before enabling options.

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

The runnable strategy is the weekly Nifty 200 equity rehearsal. The universe collector archives official constituent snapshots. Commodity and currency ingestion, derivative accounting and cross-asset execution are planned work. The first M1 component checks archived Upstox daily OHLCV data and receipt-time visibility. Historical index composition, sector coverage, exchange-calendar completeness, adjustment testing and licensing evidence are open. Upstox candle history alone does not supply this reference history.

The [peer strategy study](data/peer-pods.md) implements three research sleeves, a separate central risk veto, risk-budgeted combination and a chronological fixed-basket review. Its [real-data acceptance results](data/peer-study-results.json) retain rejected hypotheses and the held-out cash period.
