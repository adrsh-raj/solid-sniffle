# Honest Platform Limitations & Real-Data Boundaries

QuantDesk is built for rigorous quantitative research, but software completeness does not substitute for empirical market evidence or external authoritative data:

1. **No Live Execution**: QuantDesk contains zero broker order-routing, margin execution, or live OMS/EMS adapters.
2. **Multi-Year Indian Exchange Calendars**: Public Upstox/NSE endpoints expose only current-year (2026) holiday masters automatically. Earlier multi-year historical ranges remain flagged `OUTSIDE_COVERAGE` or `UNVERIFIED` until an authoritative historical exchange holiday JSON/CSV is imported into `/api/calendars/import` (blocking verified acceptance checks).
3. **Statutory vs Illustrative Fee Schedules**: Built-in `india_delivery`, `india_intraday`, `india_futures`, and `india_options` cost tables reflect recent statutory regimes paired with illustrative brokerage templates unless explicitly registered with verified historical effective dates via `/api/cost-models/register` under `VERIFIED_HISTORICAL`.
4. **Optional Real-Market Feeds (`NEEDS DATA`)**:
   - Expired F&O historical contracts via Upstox return HTTP 401 (`UDAPI1149`) on standard tokens; S14 runs on real markets remain `NEEDS DATA: open_interest` unless imported.
   - S15 (Event Calendar), S16 (Point-in-time Earnings Surprises), S17 (Synchronized Macro Series), and S18 (FII/DII Daily Flows) disable real-market execution cleanly until user-supplied CSV/Parquet files with verified `available_at` timestamps are ingested.
   - Nifty 50/100/200/500 historical index constituent intervals are not bundled by default; index scopes surface prominent `SURVIVORSHIP RISK` warnings unless point-in-time `membership_intervals` are registered.
5. **Corporate Actions & Microstructure**: Splits and cash dividends are supported; rights issues, demergers, and complex mergers block adjustment (`has_unsupported_actions`). Daily bar backtests fill at next bar open and assume opening participation proportional to trailing ADV; intraday limit-up/circuit locks cannot be fully captured without tick/orderbook archives.
6. **Synthetic Evidence**: Any result with `SYNTHETIC FIXTURE` demonstrates code logic and estimator behavior only — never real-market profitability — and is hard-blocked from IC promotion.
