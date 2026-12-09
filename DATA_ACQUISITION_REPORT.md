# QuantDesk — Market Data Acquisition & Store Integration Report (`DATA_ACQUISITION_REPORT.md`)

**Execution Date:** 2026-12-09 / 2026-12-10 IST  
**Branch:** `feat/quantdesk-institutional`  
**Workspace:** `/home/kali/Videos/solid-sniffle`  
**Store Root:** `private-data/market/` (`97 MB` disk usage on filesystem; `91.34 MB` reported across tracked market assets; `3.5 GB` in `private-data/workstation/` including historical caches & saved run artifacts)

---

## 1. Executive Summary of Measured Data Acquisition

All acquisition workflows executed cleanly through [`workstation/data_layer/acquire.py`](file:///home/kali/Videos/solid-sniffle/workstation/data_layer/acquire.py), [`workstation/data_layer/downloader.py`](file:///home/kali/Videos/solid-sniffle/workstation/data_layer/downloader.py), and [`workstation/data_layer/market_store.py`](file:///home/kali/Videos/solid-sniffle/workstation/data_layer/market_store.py) using preserved owner-only Upstox credentials (via [`src/quantdesk/data/credentials.py`](file:///home/kali/Videos/solid-sniffle/src/quantdesk/data/credentials.py), zero tokens printed/committed) alongside official NSE Archives, FRED/Yahoo macro series, and preserved SQLite archives.

| Metric | Observed Measured Value | Notes |
|---|---|---|
| **Canonical Instrument Master** | **`4,689`** instruments (`instrument_master_v2026-12-09-609aaab8.parquet`) | `NSE_EQ: 3,622`, `NSE_FO: 669`, `MCX_FO: 167`, `NSE_INDEX: 139`, `NCD_FO: 92` (SHA-256 prefix `609aaab8`) |
| **Daily (`1d`) OHLCV Coverage** | **`290`** instruments / **`602,395`** bars (`2016-01-01..2026-12-09`) | Includes Nifty 200 (`200`), exited Nifty 200 seed (`22`), Indices & VIX (`20`), Sector ETFs (`6`), Active MCX/FX Futures (`36`), plus Macro (`6` series stored across Parquet & `macro_series`) |
| **Intraday `1h` Coverage** | **`13`** instruments / **`44,993`** bars (`2024-12-09..2026-12-08`) | Liquid large caps & `NIFTY50_IDX` |
| **Intraday `15m` Coverage** | **`6`** instruments / **`36,942`** bars (`2025-12-09..2026-12-08`) | `INFY`, `TCS`, `RELIANCE`, `HDFCBANK`, `ICICIBANK`, `NIFTY50_IDX` |
| **Intraday `5m` Coverage** | **`6`** instruments / **`55,008`** bars (`2026-06-12..2026-12-08`) | `INFY`, `TCS`, `RELIANCE`, `HDFCBANK`, `ICICIBANK`, `NIFTY50_IDX` |
| **Cross-Asset Macro Series** | **`6`** series / **`15,174`** rows (`2016-12-09..2026-12-09`) | `USDINR: 2,601`, `BRENT: 2,516`, `GOLD: 2,515`, `DXY: 2,515`, `SILVER: 2,514`, `US10Y: 2,513` |
| **NSE Institutional Flows (`fii_dii_flows`)** | **`65`** sessions (`2026-09-03..2026-12-08`) | NSE `fao_participant_oi` latest rolling archive |
| **NSE F&O OI (`fno_bhav_oi`)** | **`11,160`** contract rows across **`25`** dates (`2026-11-03..2026-12-08`) | NSE UDiFF F&O BhavCopy |
| **NSE Delivery % (`delivery_daily`)** | **`176,136`** rows across **`65`** dates (`2026-09-03..2026-12-08`) | NSE `sec_bhavdata_full` |
| **Corporate Actions (`corporate_actions`)** | **`2,729`** records (`2,613` dividend + `116` split) | `2016-12-09..2026-11-30` (`222` checked equity instruments) |
| **Verified Trading Calendars** | **`11`** years (`NSE_EQUITY_2016_V1..NSE_EQUITY_2026_V1`) | Status `VERIFIED` against historical NSE index/CM sessions |
| **Resumable Download Checkpoints** | **`1,309`** chunk checkpoints (`1,309 succeeded`, `0 failed`) | Deterministic SHA-256 raw payload hashes + rate limiting & retry |

---

## 2. Equity Universes & Mapping Audit

Every official NSE index constituent list was resolved against the canonical Upstox instrument master (`NSE.json.gz` + `EQUITY_L.csv`):

| Universe ID | Expected | Mapped | Unmapped | Ambiguous | Missing History | Survivorship Label |
|---|---:|---:|---:|---:|---:|---|
| **`NIFTY50`** | `50` | `50` | `0` | `0` | `0` | `CURRENT-CONSTITUENT BACKFILL — SURVIVORSHIP BIAS PRESENT` |
| **`NIFTY100`** | `100` | `100` | `0` | `0` | `0` | `CURRENT-CONSTITUENT BACKFILL — SURVIVORSHIP BIAS PRESENT` |
| **`NIFTY200`** | `200` | `200` | `0` | `0` | `0` | `CURRENT-CONSTITUENT BACKFILL — SURVIVORSHIP BIAS PRESENT` |
| **`NIFTY500`** | `500` | `500` | `0` | `0` | `0` | `CURRENT-CONSTITUENT BACKFILL — SURVIVORSHIP BIAS PRESENT` |
| **`NIFTY200_WITH_SEED`** | `222` | `222` | `0` | `0` | `0` | `200` current + `22` exited historical seed rows |

### Nifty 200 (`NIFTY_200` · `1d`) Bar-Count Distribution (`473,162` bars total)

- **Minimum:** `122` bars (`VAML`, listed `2026-06-15`)
- **Median:** `2,706` bars
- **Mean:** `2,365.8` bars
- **Maximum:** `2,709` bars
- **Post-2016 Late Listings Preserved Without Fabricated Backfill:** `VAML` (`122`), `ICICIAMC` (`239`, `2025-12-19`), `MEESHO` (`246`, `2025-12-10`), `GROWW` (`266`, `2025-11-12`), `TMCV` (`266`, `2025-11-12`), `LENSKART` (`268`, `2025-11-10`), `LGEINDIA` (`285`, `2025-10-14`), `TATACAP` (`286`, `2025-10-13`), `ENRIN` (`365`, `2025-06-19`), `VMM` (`489`, `2024-12-18`).

---

## 3. Bulk Download Job Execution Ledger

From `private-data/market/manifests/last_acquisition_report.json` plus post-report ETF acquisition (`job b0f2e93f75744a23`):

| Stage / Job ID | Scope / Universe | Timeframe | Completed / Total | Failed | Bars | Measured Throughput |
|---|---|---|---:|---:|---:|---:|
| Stage B (`96070f925dd54030`) | `INDICES_ALL` (Benchmarks, Sector Indices & India VIX) | `1d` | `20 / 20` | `0` | `51,725` | `3,971.44 bars/s` |
| Stage A (`e5cb1af6012a4ac8`) | `NIFTY200_WITH_SEED` (Current + Exited Seed Equities) | `1d` | `222 / 222` | `0` | `518,970` | `775.62 bars/s` |
| Stage A ETF (`b0f2e93f75744a23`) | `NIFTYBEES, BANKBEES, ITBEES, JUNIORBEES, PHARMABEES, GOLDBEES` | `1d` | `6 / 6` | `0` | `13,768` | `405.57 bars/s` |
| Stage C (`d993390f4a6e470b`) | `INTRADAY_LIQUID` | `1h` | `13 / 13` | `0` | `44,993` | `5,009.25 bars/s` |
| Stage C (`ffecf7723b374b20`) | `CUSTOM` (5 Liquid Equities + `NIFTY50_IDX`) | `15m` | `6 / 6` | `0` | `36,942` | `4,508.56 bars/s` |
| Stage C (`0d3169c6e78544b3`) | `CUSTOM` (5 Liquid Equities + `NIFTY50_IDX`) | `5m` | `6 / 6` | `0` | `55,008` | `10,755.15 bars/s` |
| Stage D (`06bb23bda2544984`) | `ACTIVE_FUTURES` (MCX / NCD FX / NSE) | `1d` | `36 / 36` | `0` | `2,712` | `440.81 bars/s` |

---

## 4. Assembled Canonical Research Datasets (`catalog.duckdb`)

The default UI selector now prioritizes multi-symbol research scopes before legacy `5m` captures (`16` registered datasets: `11` assembled central-store snapshots + `4` preserved Upstox replay captures + `1` labeled synthetic fixture):

| Dataset ID (Prefix) | Name | Symbols | Rows | Date Span | Timeframe | Price Basis |
|---|---|---:|---:|---|---|---|
| `4fe2ad884510` | `Market · NIFTY_200 (NIFTY_200) · 1d` | `200` | `473,162` | `2016-01-01..2026-12-08` | `1d` | `vendor-adjusted` |
| `4dd8e5d06544` | `Market · SECTOR (Banks,NBFC/Financials) · 1d` | `52` | `115,622` | `2016-01-01..2026-12-08` | `1d` | `vendor-adjusted` |
| `e4eac4fefdba` | `Market · CROSS_ASSET (CROSS_ASSET) · 1d` | `48` | `69,155` | `2016-01-01..2026-12-09` | `1d` | `raw` |
| `b105a7efc3f1` | `Market · INDEX (INDEX) · 1d` | `20` | `51,725` | `2016-01-01..2026-12-08` | `1d` | `raw` |
| `1917c57093fe` | `Market · SECTOR (IT) · 1d` | `13` | `32,275` | `2016-01-01..2026-12-08` | `1d` | `vendor-adjusted` |
| `731a982ef5dd` | `Market · CUSTOM_BASKET (Sector ETFs) · 1d` | `6` | `13,768` | `2016-01-01..2026-12-08` | `1d` | `vendor-adjusted` |
| `b522a71bdcfe` | `Market · COMMODITY (Active Futures) · 1d` | `25` | `2,964` | `2026-01-02..2026-12-09` | `1d` | `raw` |
| `a7798de7bb2f` | `Market · SINGLE (NIFTY50_IDX) · 1d` | `1` | `2,709` | `2016-01-01..2026-12-08` | `1d` | `raw` |
| `547308032cd1` | `Market · SINGLE (INFY) · 1d` | `1` | `2,706` | `2016-01-01..2026-12-08` | `1d` | `vendor-adjusted` |
| `880353a9338f` | `Market · SINGLE (NIFTYBEES) · 1d` | `1` | `2,706` | `2016-01-01..2026-12-08` | `1d` | `vendor-adjusted` |
| `1d7b7a116293` | `Market · CURRENCY (Active Futures) · 1d` | `2` | `480` | `2026-01-02..2026-12-09` | `1d` | `raw` |
| `41597d71c470` | `Upstox · Nifty 50 · 2025-01-01–2025-01-31` *(preserved)* | `50` | `1,150` | `2025-01-01..2025-01-31` | `None` | `unknown` |
| `37a144f09a40` | `Upstox · India VIX · 2025-01-01–2026-12-08` *(preserved)* | `1` | `480` | `2025-01-01..2026-12-08` | `1d` | `raw` |
| `0ed62b3fafc5` | `Upstox · INFY · 5m · 2026-12-01–2026-12-08` *(preserved)* | `1` | `454` | `2026-12-01..2026-12-08` | `5m` | `raw` |
| `f3e47502ced4` | `Upstox · Nifty Midcap 150 · Capital Goods` *(preserved)* | `16` | `368` | `2025-01-01..2025-01-31` | `None` | `unknown` |
| `4721d7bd0d4b` | `Synthetic demo · seed 314159` *(test fixture)* | `1` | `180` | `2024-01-01..2024-09-06` | `None` | `None` |

---

## 5. Explicitly Unavailable Optional Datasets (Never Fabricated)

Pursuant to the zero-fabrication mandate, the following datasets remain marked `NEEDS DATA` (`GET /api/market/optional-schemas` documents exact schemas & CSV import formats):

1. **Statutory Point-in-Time Fundamentals & Earnings Surprises (`S16` PEAD):** Upstox V2 fundamentals lack statutory filing timestamps (`pit_filing_timestamp_verified=False`), and institutional pre-announcement consensus EPS estimates are unavailable without external data licensing.
2. **Authoritative Multi-Year Exchange Event Calendar (`S15` Expiry & Event Edge):** Not fetched/fabricated; `event_calendar` must be imported explicitly.
3. **Full Multi-Year Pre-2026 Point-in-Time Index Additions/Removals:** Historical membership intervals beyond the 22 exited seed members are explicitly flagged `CURRENT-CONSTITUENT BACKFILL — SURVIVORSHIP BIAS PRESENT`.
4. **Expired Upstox Derivatives Archive:** Upstox `/v2/expired-instruments/*` returned `HTTP 401 UDAPI1149` (paid Upstox Plus entitlement required); historical F&O contract data is supplied for `25` sessions via NSE UDiFF BhavCopy.
