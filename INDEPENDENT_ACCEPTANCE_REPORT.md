# QuantDesk — Independent End-to-End Acceptance & Remediation Report (`INDEPENDENT_ACCEPTANCE_REPORT.md`)

**Verification Date:** 2026-12-10 IST  
**Branch:** `feat/quantdesk-institutional`  
**Base Tested Commit Before Final Delivery:** `746bfec46a50d5cfecf78b374559b187dec1e2b5` *(acceptance fixes & reports committed cleanly atop `feat/quantdesk-institutional`)*  
**Hardware / Runtime:** `Intel(R) Core(TM) i5-10200H CPU @ 2.40GHz` (`8` vCPUs, `15 GiB` RAM), Linux, Python `3.11.9`, Node/Vite `6.4.1`, `/usr/bin/google-chrome` (headless Playwright `1.65.3`), DuckDB `1.3.2`

---

## 1. Post-Final-Edit Test & Build Results

All test suites, lint checks, static guards, and frontend builds were executed **after the final code edit** with **zero failures or skips**:

| Suite / Check | Exact Execution Command | Measured Outcome |
|---|---|---|
| **Python Dependency Check** | `workstation/.venv/bin/python -m pip check` | `No broken requirements found.` (`0` conflicts) |
| **Lint (`ruff`)** | `workstation/.venv/bin/ruff check workstation/api.py workstation/upstox_feed.py workstation/data_layer workstation/signals workstation/research_lab workstation/tests/test_market_infrastructure.py workstation/tests/test_p*.py` | `All checks passed!` |
| **Frontend TypeCheck & Production Build** | `cd workstation/frontend && npm run build` (`tsc --noEmit && vite build`) | Exit `0` (`595` modules, `dist/assets/index-BNcaKRPZ.js` built in `4.76s`) |
| **Core Package Suite** | `PYTHONPATH=src workstation/.venv/bin/python -m unittest discover -s tests -v` | **`11 / 11` PASS** (`1.833s`): `test_pipeline` (5), `test_universe` (4), `test_upstox` (2) |
| **Workstation Complete Suite** | `workstation/.venv/bin/python -m unittest discover -s workstation/tests -v` | **`62 / 62` PASS** (`126.240s`): `test_p1_foundation` (10), `test_p2_engine` (9), `test_m1` (6), `test_p3_research_lab` (5), `test_p4_strategies` (5), `test_market_infrastructure` (4), `test_p1_p2_remediation` (4), `test_p5_portfolio_risk` (4), `test_p6_validation` (4), `test_p7_comparison` (2), `test_p8_ic_governance` (2), `test_p10_acceptance` (2), `test_upstox_institutional` (2), `test_p9_terminal_ui` (1), `test_basket` (1), `test_feed` (1) |
| **Pytest Confirmation (Market Infra + P10 Chrome)** | `workstation/.venv/bin/python -m pytest workstation/tests/test_market_infrastructure.py workstation/tests/test_p10_acceptance.py -v` | **`6 / 6` PASS** (`36.89s`) |
| **Live Chrome E2E Sweep Across `F1–F8` (`http://127.0.0.1:8767`)** | Headless `/usr/bin/google-chrome` via Playwright against `make workstation` daemon | **PASS**: `0` console errors, `0` page errors, `0` HTTP `>= 400` errors; verified `BT S19`, stale banner on strategy switch, `BT S13 INFY` sync, `F2` cross-sectional ECharts SVGs & populated IC Horizons Matrix, `F3` MVO/factor model, `F4` CSCV/cost/delay stress, `F5` live risk gate & layer ablation, `F6` compatible compare & Pareto explorer, `F7` IC Governance, `F8` `4,689` / `1,501` / `MATCH:50` & coverage matrix, and `page.reload()` dataset persistence |

---

## 2. Phase Verification Summary (`P1–P11`)

| Phase | Scope & Verification Highlights | Status |
|---|---|---|
| **P1 Foundation & Feeds** | Canonical schemas, DuckDB migrations `001..005`, partitioned Parquet, PIT joins, multi-year NSE calendar registry (`11` verified years `2016–2026`), 19-sector taxonomy, Upstox v2/v3 chunking, 401 fail-fast, token redaction | **VERIFIED** |
| **P2 Simulation Kernel & Costs** | Causal t->t+1 open fill kernel, `zero_volume_no_fill`, Decimal/paise NAV accounting, India cost modes (`VERIFIED_HISTORICAL` rejection confirmed vs `ILLUSTRATIVE`), full event/vector parity, zero live-order static guard | **VERIFIED** |
| **P3 Signal Research Lab** | Vectorized Spearman IC, HAC t-stat, decay/half-life, quantiles/spread/monotonicity/breakeven bps, single-asset time-series mode, train-only orthogonalisation, 7 walk-forward combiners (live `IT_1D` vectorized to `12.11s`) | **VERIFIED** |
| **P4 Strategy Library (`S01–S20`)** | All 20 strategies verified mathematically (`s01..s20`), dependency-ordered, prefix-invariant, short-leg gated, tested on real NSE multi-symbol, ETF, macro, FII/DII, and MCX futures datasets (`S15`/`S16` explicitly gated `NEEDS DATA`) | **VERIFIED** |
| **P5 Portfolio & Independent Risk** | All 7 optimisers (`equal`, `inverse_vol`, `erc`, `hrp`, `shrinkage_mvo`, `black_litterman`, `cost_aware`), Barra factor risk w/ missing-fundamental deactivation, Risk Engine drawdown kill-switch (`0.0x`), layer ablation, VaR/CVaR, crisis windows | **VERIFIED** |
| **P6 Validation & Holdout Governance** | PSR, DSR, MinTRL, CSCV PBO, purged/embargoed K-Fold/CPCV, parameter stability, stationary block MC, placebos, cost/delay stress, DuckDB persistent `holdout_registry` lock | **VERIFIED** |
| **P7 Comparison & Shared-Capital Combine** | Multi-run comparison policies (`common_dates`, `strict_fail`, `union_sparse_disclosure`), correlation matrix, netted-turnover shared-capital combine & Pareto frontier | **VERIFIED** |
| **P8 Investment Committee Governance** | Hash-locked pre-registration, 100-pt scorecard (`0.0` missing evidence, hard blocks verified blocking direct `SCALED` transition with HTTP `422`), Paper-only gates, searchable journal, HTML (`3,293 B`) & PDF (`3,119 B`) memos | **VERIFIED** |
| **P9 Institutional Bloomberg Terminal** | Resizable 3-pane React/TS terminal, Command Bar (`BT`, `IC`, `OPT`, `WF`, `CMP`, `RISK`, `DOSSIER`, `MEMO`), `F1–F8` navigation, SVG ECharts + TanStack virtualized blotter, persistent badges | **VERIFIED** |
| **P10 Hardening & P11 Real Market Data** | Full `2016–2026` real market acquisition (`602,395` daily bars + intraday + macro + NSE flows/FO/delivery + `50/50` BhavCopy recon + `1,501` quarantine + `1,309` checkpoints) and full Chrome E2E verification | **VERIFIED** |

---

## 3. API Endpoint Coverage (`94` Registered `/api/*` Routes)

Live FastAPI schema introspection (`workstation.api:app`) confirmed **94** unique method/path routes covering datasets (`7`), market store & bulk control (`11`), strategies & runs/jobs (`11`), Upstox v2/v3 adapters (`11`), research diagnostics/combine (`3`), portfolio & risk (`4`), validation & holdout (`6`), comparison & workspaces (`7`), calendars/capabilities/costs/taxonomy/linkage (`9`), and IC governance/memos/journal/incubation/model-risk (`15`), plus preview/health/trials/audit routes.

---

## 4. Defects Discovered & Fixed During Real-Data Integration and E2E Acceptance

| Defect Discovered | Root Cause | Fix Applied & File(s) |
|---|---|---|
| **`S14` crash (`ValueError: truth value of a DataFrame is ambiguous`)** | Boolean check on `optional_data.get("fno_chain")` when real `pd.DataFrame` passed | Fixed explicit `isinstance(..., pd.DataFrame)` and bar-count checks in [`base.py`](file:///home/kali/Videos/solid-sniffle/workstation/signals/base.py) & [`s14_fobc.py`](file:///home/kali/Videos/solid-sniffle/workstation/signals/s14_fobc.py) |
| **`S07` / `S08` JSON serialization failure** | `pd.Timestamp` diagnostic keys unhandled in JSON encoder | Fixed in [`s07_dcre.py`](file:///home/kali/Videos/solid-sniffle/workstation/signals/s07_dcre.py), [`s08_btpo.py`](file:///home/kali/Videos/solid-sniffle/workstation/signals/s08_btpo.py), and `_sanitize_json_numbers` in [`api.py`](file:///home/kali/Videos/solid-sniffle/workstation/api.py#L682) |
| **Pandas `FutureWarning` on `.pct_change()`** | Default padding deprecation across pandas versions | Updated to `.pct_change(fill_method=None)` across strategy, risk, validation & Signal Lab modules |
| **Stale Backtest Display & Command Bar State Drift** | Changing strategy/dataset left prior run displayed unlabeled (`S19` showing `Channel Breakout`); `BT` command lagged React state on symbol override | Added `stale-run-banner` detection & `dsOvr`/`symOvr` resolution in [`main.tsx`](file:///home/kali/Videos/solid-sniffle/workstation/frontend/src/main.tsx) |
| **`F2 Signal Lab` Empty Quantiles & Horizon Columns** | Frontend read `d.quantiles` directly as array and `alpha_half_life_days`, ignoring backend `d.quantiles.quantiles` and `alpha_half_life_sessions` | Updated [`TerminalPanels.tsx`](file:///home/kali/Videos/solid-sniffle/workstation/frontend/src/components/TerminalPanels.tsx#L40-L176) to handle both cross-sectional nested dicts and time-series fields |
| **`F5 Risk & Stress` 422 on Real Datasets** | `RiskStressPanel` hardcoded synthetic symbols `"SYN_BANK_A"` / `"SYN_IT_A"` when clicking Evaluate on NSE datasets | Dynamically initialized from active dataset `symbols` in [`TerminalPanels.tsx`](file:///home/kali/Videos/solid-sniffle/workstation/frontend/src/components/TerminalPanels.tsx#L528-L595) & [`main.tsx`](file:///home/kali/Videos/solid-sniffle/workstation/frontend/src/main.tsx#L1289-L1297) |
| **`F6 Compare` Incompatible Auto-Selection** | Default selection picked latest 3 mixed-universe runs (throwing date mismatch) | Grouped `defaultCompareGroup` by compatible dataset/span in [`TerminalPanels.tsx`](file:///home/kali/Videos/solid-sniffle/workstation/frontend/src/components/TerminalPanels.tsx#L620-L645) |
| **API & Signal Lab Latency Bottlenecks** | Full JSON run deserialization on `/api/runs` (`23.59s`), unpruned `/api/strategies` reads (`6.96s`), and per-date Python groupby in `diagnostics.py` (`82.53s` on `IT_1D`) | Added `run_summaries` cache (`0.042s`), `check_only=True` pruning (`0.72s`), and vectorized array indexing + fast Spearman (`12.11s`) |

---

## 5. Browser Screenshot Evidence (`docs/evidence/P11_DATA/`)

Updated verified renders captured after final code edits & visually inspected:
- [`01_f1_backtest.png`](file:///home/kali/Videos/solid-sniffle/docs/evidence/P11_DATA/01_f1_backtest.png) — `BT S13 INFY` candlestick + BUY/SELL markers + blotter (`243` fills)
- [`03_f2_signal_lab.png`](file:///home/kali/Videos/solid-sniffle/docs/evidence/P11_DATA/03_f2_signal_lab.png) — `S19` on `SECTOR (IT)` (`HALF-LIFE: 26.8d`, `RECOMMENDED HOLD: 1d`, `COVERAGE: 85.58%`, decay + green Q1..Q5 bars + IC Horizons table)
- [`04_f3_portfolio.png`](file:///home/kali/Videos/solid-sniffle/docs/evidence/P11_DATA/04_f3_portfolio.png) — `cost_aware` optimal solver on `NIFTY_200` + Barra missing-factor disclosure
- [`05_f4_validation.png`](file:///home/kali/Videos/solid-sniffle/docs/evidence/P11_DATA/05_f4_validation.png) — `S13` on `INFY` validation KPIs, skepticism warnings, 1x–3x cost stress, 0–3 delay stress, Holdout lock
- [`06_f5_risk_stress.png`](file:///home/kali/Videos/solid-sniffle/docs/evidence/P11_DATA/06_f5_risk_stress.png) — Real `NIFTY_200` risk evaluation (`0.75x`, VaR/CVaR, layer ablation SVG chart, `ABB`/`360ONE` audit events, crisis availability)
- [`07_f6_compare_combine.png`](file:///home/kali/Videos/solid-sniffle/docs/evidence/P11_DATA/07_f6_compare_combine.png) — `S08, S01, S17, S19` rebased overlay, correlation heatmap, Pareto & overfitting warning
- [`08_f7_governance.png`](file:///home/kali/Videos/solid-sniffle/docs/evidence/P11_DATA/08_f7_governance.png) — `Investment Committee Governance (PAPER ONLY)`
- [`09_f8_data_calendars.png`](file:///home/kali/Videos/solid-sniffle/docs/evidence/P11_DATA/09_f8_data_calendars.png) — `4,689` Master, `11 yrs` Verified Calendars, `1501 / MATCH:50`, `360ONE` coverage matrix

---

## 6. Explicit Remaining Limitations / NOT DONE Without External Licensed Feeds

1. **`S15` (`event_calendar`) and `S16` (`results_calendar` / PIT consensus EPS surprises):** Explicitly blocked (`NEEDS_OPTIONAL_DATA`); zero fabricated event dates or consensus numbers were created.
2. **Survivorship-Free Pre-2026 Index Constituent History:** Public NSE endpoints supply current constituent lists (augmented by 22 exited seed members from preserved archives). Historical index backfills remain prominently marked `SURVIVORSHIP RISK` and block unbiased validation claims.
3. **Upstox Expired Derivatives (`/v2/expired-instruments/*`):** Returned `HTTP 401 UDAPI1149` (paid Upstox Plus entitlement required); historical F&O contract OI is restricted to the `25`-day NSE UDiFF F&O BhavCopy window (`2026-11-03..2026-12-08`) plus active MCX/NCD contracts.
4. **Spot Equity Historical `S14` Economics:** Cash equities have `open_interest = 0`; `S14` backtesting is valid on derivatives/commodities with real OI (verified on `COMMODITY` Active Futures).
5. **Brokerage Schedule Verification (`india_delivery` vs `upstox_*`):** Pre-2026 historical backtests run under `ILLUSTRATIVE` `india_delivery` costs (`VERIFIED_HISTORICAL` rejects unverified historical dates as designed).
6. **Clean-checkout Upstox acquisition:** Running without a locally saved Upstox token cannot download live Upstox bars until credentials are configured, though all `62` workstation tests + `11` core tests run offline via deterministic mocks and preserved fixtures.
