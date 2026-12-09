# QuantDesk — Strategy Data Readiness & Real-Data Acceptance Tests (`STRATEGY_DATA_READINESS.md`)

**Verification Date:** 2026-12-09 / 2026-12-10 IST  
**Branch:** `feat/quantdesk-institutional`  
**Live Server Verified:** `http://127.0.0.1:8767`

---

## 1. Dynamic Capability Matrix (`S01–S20` via `GET /api/strategies?dataset_id=...`)

Evaluated dynamically against live assembled datasets in DuckDB:

- **`SINGLE (INFY)` (`547308032cd1`, 1 symbol, 2,706 daily bars):** **`7 READY`** (`S09`, `S10`, `S12`, `S13`, `S14`*see note*, `S18`, `S20`), **`11 INSUFFICIENT_INSTRUMENTS`**, **`2 NEEDS_OPTIONAL_DATA`** (`S15`, `S16`).
- **`NIFTY_200` (`4fe2ad884510`, 200 symbols, 473,162 daily bars) & `SECTOR (IT)` (`1917c57093fe`, 13 symbols, 32,275 daily bars):** **`18 READY`**, **`2 NEEDS_OPTIONAL_DATA`** (`S15`, `S16`).
- **`COMMODITY` Active Futures (`b522a71bdcfe`, 25 contracts, 2,964 bars):** **`18 READY`**, **`2 NEEDS_OPTIONAL_DATA`** (`S15`, `S16`).

| ID | Strategy Name | Module | Warmup | Required Datasets | `SINGLE (INFY)` State | `NIFTY_200` State | Practical Notes on Real Data |
|---|---|---|---:|---|---|---|---|
| **S01** | Sector Relative-Strength Rotation | [`s01_srsr.py`](file:///home/kali/Videos/solid-sniffle/workstation/signals/s01_srsr.py) | `60` | `ohlcv`, `multi_symbol` | `INSUFFICIENT_INSTRUMENTS` | **`READY`** | Rotates across mapped 19-sector taxonomy |
| **S02** | Industry Lead-Lag Chain | [`s02_illc.py`](file:///home/kali/Videos/solid-sniffle/workstation/signals/s02_illc.py) | `50` | `ohlcv`, `multi_symbol` | `INSUFFICIENT_INSTRUMENTS` | **`READY`** | Uses linkage graph / macro optional inputs |
| **S03** | Sector-Neutral Residual Reversion | [`s03_snrr.py`](file:///home/kali/Videos/solid-sniffle/workstation/signals/s03_snrr.py) | `65` | `ohlcv`, `multi_symbol` | `INSUFFICIENT_INSTRUMENTS` | **`READY`** | L/S neutral requires FUTURES/INTRADAY mode |
| **S04** | Intra-Industry Pairs Engine | [`s04_iipe.py`](file:///home/kali/Videos/solid-sniffle/workstation/signals/s04_iipe.py) | `65` | `ohlcv`, `multi_symbol` | `INSUFFICIENT_INSTRUMENTS` | **`READY`** | BH-FDR cointegration + Kalman hedge ratio |
| **S05** | Group / Cluster Contagion | [`s05_gcc.py`](file:///home/kali/Videos/solid-sniffle/workstation/signals/s05_gcc.py) | `50` | `ohlcv`, `multi_symbol` | `INSUFFICIENT_INSTRUMENTS` | **`READY`** | Business group / cluster spillover |
| **S06** | Sector Relative-Value Spreads | [`s06_srvs.py`](file:///home/kali/Videos/solid-sniffle/workstation/signals/s06_srvs.py) | `65` | `ohlcv`, `multi_symbol` | `INSUFFICIENT_INSTRUMENTS` | **`READY`** | Gated by `S09` volatility regime + VIX |
| **S07** | Dispersion & Correlation Regime | [`s07_dcre.py`](file:///home/kali/Videos/solid-sniffle/workstation/signals/s07_dcre.py) | `35` | `ohlcv`, `multi_symbol` | `INSUFFICIENT_INSTRUMENTS` | **`READY`** | Pairwise correlation / return dispersion |
| **S08** | Breadth Thrust & Participation | [`s08_btpo.py`](file:///home/kali/Videos/solid-sniffle/workstation/signals/s08_btpo.py) | `55` | `ohlcv`, `universe_constituents` | `INSUFFICIENT_INSTRUMENTS` | **`READY`** | Requires `>= 4` constituent symbols |
| **S09** | Volatility Regime Switcher | [`s09_vrs.py`](file:///home/kali/Videos/solid-sniffle/workstation/signals/s09_vrs.py) | `65` | `ohlcv` | **`READY`** | **`READY`** | Causal forward-filter HMM / realized-vol regime |
| **S10** | Opening-Gap Behaviour Model | [`s10_ogbm.py`](file:///home/kali/Videos/solid-sniffle/workstation/signals/s10_ogbm.py) | `35` | `ohlcv` | **`READY`** | **`READY`** | Overnight gap continuation/reversion |
| **S11** | Liquidity-Shock Reversal | [`s11_lsr.py`](file:///home/kali/Videos/solid-sniffle/workstation/signals/s11_lsr.py) | `25` | `ohlcv`, `multi_symbol` | `INSUFFICIENT_INSTRUMENTS` | **`READY`** | Optionally ingests `delivery_daily` (`176,136` rows) |
| **S12** | Overnight vs Intraday Decomposition | [`s12_ovid.py`](file:///home/kali/Videos/solid-sniffle/workstation/signals/s12_ovid.py) | `25` | `ohlcv` | **`READY`** | **`READY`** | Close-to-open vs open-to-close factor |
| **S13** | Multi-Speed Volatility-Scaled Trend | [`s13_msvt.py`](file:///home/kali/Videos/solid-sniffle/workstation/signals/s13_msvt.py) | `25` | `ohlcv` | **`READY`** | **`READY`** | Verified on `INFY` & `NIFTYBEES` |
| **S14** | Futures OI Buildup Classifier | [`s14_fobc.py`](file:///home/kali/Videos/solid-sniffle/workstation/signals/s14_fobc.py) | `25` | `ohlcv`, `open_interest` | `READY`* | `READY`* | Schema includes `open_interest`, but spot equity OI is `0`; verified execution on **`COMMODITY` Active Futures** (`346` fills) |
| **S15** | Expiry & Event Calendar Edge | [`s15_eece.py`](file:///home/kali/Videos/solid-sniffle/workstation/signals/s15_eece.py) | `30` | `ohlcv`, `event_calendar` | `NEEDS_OPTIONAL_DATA` | `NEEDS_OPTIONAL_DATA` | Strictly blocked (`event_calendar` absent; never fabricated) |
| **S16** | Results Drift (PEAD) | [`s16_rd.py`](file:///home/kali/Videos/solid-sniffle/workstation/signals/s16_rd.py) | `5` | `ohlcv`, `results_calendar` | `NEEDS_OPTIONAL_DATA` | `NEEDS_OPTIONAL_DATA` | Strictly blocked (`results_calendar` / EPS surprises absent) |
| **S17** | Macro Sensitivity Tilt | [`s17_mst.py`](file:///home/kali/Videos/solid-sniffle/workstation/signals/s17_mst.py) | `65` | `ohlcv`, `macro`, `multi_symbol` | `INSUFFICIENT_INSTRUMENTS` | **`READY`** | Executed cleanly with 6 live macro series |
| **S18** | Flow Conditioned Index Model | [`s18_fcim.py`](file:///home/kali/Videos/solid-sniffle/workstation/signals/s18_fcim.py) | `35` | `ohlcv`, `fii_dii` | **`READY`** | **`READY`** | Executed cleanly using 65d `fii_dii_flows` on `NIFTYBEES` |
| **S19** | Technical Quality-Momentum-LowVol | [`s19_tqml.py`](file:///home/kali/Videos/solid-sniffle/workstation/signals/s19_tqml.py) | `40` | `ohlcv`, `multi_symbol` | `INSUFFICIENT_INSTRUMENTS` | **`READY`** | Technical quality when PIT fundamentals omitted |
| **S20** | Meta-Strategy Allocator | [`s20_msa.py`](file:///home/kali/Videos/solid-sniffle/workstation/signals/s20_msa.py) | `50` | `ohlcv` | **`READY`** | **`READY`** | Adaptive allocation across sleeve signals |

---

## 2. Executed Real-Data Acceptance Backtests (Tests A–H + Additional Multi-Asset Runs)

**Disclaimer:** These runs validate execution correctness, accounting identity, transaction cost charging (`india_delivery`, `ILLUSTRATIVE` mode, ₹10,00,000 starting capital unless noted), and real-data pipeline integration. None of these results claim live-trading profitability, and all index-universe tests disclose `CURRENT-CONSTITUENT BACKFILL — SURVIVORSHIP BIAS PRESENT`.

| Acceptance Case | Strategy & Scope | Run ID (Full SHA-256) | Dataset ID | Syms | Obs | Fills | Date Span | Gross P&L (INR) | Costs (INR) | Net P&L (INR) | Net Ret | Max DD | Status / Diagnostic Explanation |
|---|---|---|---|---:|---:|---:|---|---:|---:|---:|---:|---:|---|
| **Test A** | `S13` on `SINGLE (INFY)` `1d` | `192cc4a4a7e235c9402df2b7182d3e52a641249c6c8c864b20bf576532e7cdaf` | `547308032cd1` | `1` | `2,706` | `243` | `2016-01-01..2026-12-08` | `+199,014.12` | `259,582.19` | `-60,568.07` | `-6.06%` | `39.38%` | **PASS** — turnover cost drag overwhelms gross trend alpha |
| **Test B** | `S19` (`top_n=15`) on `NIFTY_200` `1d` | `8a80cdefaa3ddb242f95c9943ab06da05f9aaa6c3c33f05ba536d398886aa457` | `4fe2ad884510` | `200` | `2,709` | `7,326` | `2016-01-01..2026-12-08` | `+1,464,457.61` | `114,970.59` | `+1,349,487.02` | `+134.95%` | `15.59%` | **PASS** (`SURVIVORSHIP RISK`) |
| **Test C** | `S01` (`top_k=3`) on `NIFTY_200` `1d` | `59cc0ff0caf793f94193d4989890e4b6c8af9e0e48fcd34d6c0c69b89d180d56` | `4fe2ad884510` | `200` | `2,709` | `12,601` | `2016-01-01..2026-12-08` | `+403,051.11` | `173,104.15` | `+229,946.96` | `+22.99%` | `5.82%` | **PASS** (19-sector taxonomy rotation) |
| **Test C2** | `S01` on `INDEX` (`20` indices) `1d` | `73ca3255ce446ec7255f3f4eda9f0a23f992d6b9d0ef9f5d73d9183fda0480ef` | `b105a7efc3f1` | `20` | `2,709` | `0` | `2016-01-01..2026-12-08` | `0.00` | `0.00` | `0.00` | `0.00%` | `0.00%` | **PASS** (Upstox indices report `volume=0`; `zero_volume_no_fill`) |
| **Test D** | `S04` (`train=120`) on `SECTOR (IT)` `1d` | `59927664ce6a3c89c34fe2310c74897a5bcac1982d01fa20cfb01433192808b1` | `1917c57093fe` | `13` | `2,708` | `0` | `2016-01-01..2026-12-08` | `+0.04` | `0.00` | `+0.04` | `+0.00%` | `0.00%` | **PASS** — discovered `TATAELXSI/TECHM` (`p=0.00237, q=0.05325`), then `coint_break_stop` halted `332` bars legitimately; `+0.04` is float paise allocation rounding across 13 sleeves |
| **Test E** | `S07` on `NIFTY_200` `1d` | `cb34744fde0f1e54b9c8fcde35d97ec24f4fc5602a9ab0684eb2909584b40a26` | `4fe2ad884510` | `200` | `2,709` | `25,185` | `2016-01-01..2026-12-08` | `+1,015,098.53` | `403,731.75` | `+611,366.78` | `+61.14%` | `31.49%` | **PASS** (`SURVIVORSHIP RISK`) |
| **Test F** | `S08` on `NIFTY_200` `1d` | `4b5fd75ea1d27a3e676b3422312c227d1eb111cfc640573b5770eb68c70f34a0` | `4fe2ad884510` | `200` | `2,709` | `21,799` | `2016-01-01..2026-12-08` | `+4,889,686.59` | `532,815.20` | `+4,356,871.39` | `+435.69%` | `26.49%` | **PASS** (`SURVIVORSHIP RISK`) |
| **Test G1** | `S13` on `SINGLE (NIFTY50_IDX)` `1d` | `0bdd11291e6cbaf10db25b4c12b7b0032418628c1575b1e1bb5242f4973188b0` | `a7798de7bb2f` | `1` | `2,709` | `0` | `2016-01-01..2026-12-08` | `0.00` | `0.00` | `0.00` | `0.00%` | `0.00%` | **PASS** (spot `volume=0` -> `zero_volume_no_fill`) |
| **Test G2** | `S13` on `SINGLE (NIFTYBEES)` `1d` | `20f9f97a7c00c8d64ba64dcd2e8a317278fd491c01f79e593d166418bb8e6775` | `880353a9338f` | `1` | `2,706` | `190` | `2016-01-01..2026-12-08` | `+3,421,213.01` | `495,000.54` | `+2,926,212.47` | `+292.62%` | `23.82%` | **PASS** (tradable ETF proxy with real volume) |
| **S17** | `S17` on `NIFTY_200` + `6` Macro `1d` | `69bb1cb47e744cbbdc57eca5f032467b021308a41ca8e85c408f5227df656a21` | `4fe2ad884510` | `200` | `2,709` | `33,670` | `2016-01-01..2026-12-08` | `+396,527.87` | `441,781.16` | `-45,253.29` | `-4.53%` | `17.75%` | **PASS** (`SURVIVORSHIP RISK`) |
| **S18** | `S18` on `NIFTYBEES` + `65d` FII/DII | `de519ffffdee53c9c0452b73fa87bae59d0606de3f76548de712bef250b055a1` | `880353a9338f` | `1` | `2,706` | `2` | `2016-01-01..2026-12-08` | `+15,004.78` | `2,251.14` | `+12,753.64` | `+1.28%` | `0.01%` | **PASS** (65d FII/DII window yields 2 fills) |
| **S14** | `S14` on `COMMODITY` Active Futures | `8ebf9f32d46e7323410f634affdd6680c66e55b57f538cdcebb43b791b8fb8c2` | `b522a71bdcfe` | `25` | `243` | `346` | `2026-01-02..2026-12-09` | `-23,751.00` | `16,019.90` | `-39,770.90` | `-3.98%` | `5.32%` | **PASS** (live contract-level MCX OI) |
| **F1 CMD** | `BT S13 INFY` via UI Command Bar | `6122a069a59f13dee6ddedf202a0924f8ddae3ce52e18303ed7b5c55e9ab0333` | `4fe2ad884510` | `1` | `2,706` | `243` | `2016-01-01..2026-12-08` | `+19,615.80` | `27,294.84` | `-7,679.04` | `-7.68%` | `39.87%` | **PASS** (₹1,00,000 UI default capital) |

### Test H — Multi-Strategy Comparison & Shared-Capital Combination (`S19, S01, S07, S08`)

Executed across common `2016-01-01..2026-12-08` dates on `NIFTY_200` (`[8a80cdef, 59cc0ff0, cb34744f, 4b5fd75e]`):
- **Pairwise Return Correlations (`POST /api/comparison/compare`):** `S19–S01 = 0.6066`, `S19–S07 = 0.5999`, `S19–S08 = 0.6973`, `S01–S07 = 0.5492`, `S01–S08 = 0.6958`, `S07–S08 = 0.7025`.
- **Shared-Capital Equal Combine (`POST /api/comparison/combine`, `0.25 x 4`, `trial_count=29`):** Combined Net Return **`+105.13%`** (`1.051251`), Sharpe **`0.9251`**, Annualized Vol **`7.54%`**, Max Drawdown **`17.69%`**, DSR **`0.8237`**, PSR **`0.9981`**, Netted Turnover `69.92` vs Gross `75.55` (**`7.45%`** netting cost reduction).
- **UI Verification (`F6 Compare & Combine`):** Confirmed compatible `NIFTY_200` runs auto-select (`[4b5fd7, 59cc0f, 69bb1c, 8a80cd]`), rendering clean equity overlay and correlation heatmap (`0` HTTP errors, `0` UI error banners, live `F6` screenshot `07_f6_compare_combine.png`).
