# QuantDesk — Market Data Provider Capabilities Report (`DATA_PROVIDER_CAPABILITIES.md`)

**Verification Date:** 2026-12-09 IST  
**Primary Provider:** Upstox API V3 / V2 & CDN Instrument Masters  
**Auxiliary Official Sources Probed:** NSE Archives (`nsearchives.nseindia.com`), Federal Reserve Economic Data (`fred.stlouisfed.org`), Yahoo Finance Chart Events (`query1.finance.yahoo.com`)

---

## 1. Upstox Live API Capability Probes (Observed Responses)

All probes used the locally stored Upstox token via [`src/quantdesk/data/credentials.py`](file:///home/kali/Videos/solid-sniffle/src/quantdesk/data/credentials.py) without exposing credential values.

### 1.1 Endpoint & Entitlement Probes

| Endpoint / Probe | Auth Required | HTTP Status | Observed Result & Limits |
|---|---|---|---|
| `GET /v2/user/profile` | Yes | `401 UDAPI1221` | Permitted only from configured static IP; **does not block `/v3/historical-candle`**. |
| `GET /v2/market/holidays` | No | `200 OK` | `22` official 2026 exchange holiday/special session entries. |
| `GET /v2/expired-instruments/expiries?instrument_key=NSE_INDEX\|Nifty 50` | Yes | `401 UDAPI1149` | Requires paid Upstox Plus subscription for expired derivatives. |
| `GET /v2/fundamentals/{isin}/corporate-actions` (`INE009A01021`) | Yes | `200 OK` | Returned `2` recent 2026 dividend actions with announcement & ex-dates (rolling recent window only). |
| `GET /v2/fundamentals/{isin}/{key-ratios,income-statement,balance-sheet,...}` | Yes | `200 OK` | Period strings only (e.g. `Sep 2026`) without statutory filing timestamps (`pit_filing_timestamp_verified=False`). |
| `GET /v2/charges/brokerage` | Yes | `200 OK` | Live fee breakdown (`D`/`I`, STT, exchange, SEBI, stamp, DP). |

### 1.2 Upstox V3 Historical Candle Probe Matrix (`/v3/historical-candle/{key}/{unit}/{interval}/{to}/{from}`)

Documented Rate Limits: **50 req/sec**, **500 req/min**, **2,000 req / 30 min**.  
Returned Candle Schema (`cols=7`): `[timestamp_iso_ist, open, high, low, close, volume, oi]`.

| Probe Label | Instrument Key | Unit / Interval | Requested Span | HTTP Status | Bars | Earliest -> Latest Observed | Limit / Behavior Notes |
|---|---|---|---|---|---|---|---|
| `INFY_day_2016` | `NSE_EQ\|INE009A01021` | `days/1` | `2016-01-01..2016-12-31` | `200` | `246` | `2016-01-01..2016-12-30` | Official docs: Jan 2000 onward; max **10 years (3650d)** per request. |
| `INFY_day_2025` | `NSE_EQ\|INE009A01021` | `days/1` | `2025-01-01..2025-12-01` | `200` | `228` | `2025-01-01..2025-12-01` | Chunk cleanly in <= 5-year / 1825d spans. |
| `INFY_day_2000` | `NSE_EQ\|INE009A01021` | `days/1` | `2000-01-01..2005-12-31` | `200` | `730` | `2003-01-01..2005-12-30` | Earliest INFY candle on Upstox starts `2003-01-01`. |
| `day_3660d` | `NSE_EQ\|INE009A01021` | `days/1` | `2016-01-01..2026-12-08` | `400` | `0` | — | `UDAPI1148 Invalid date range` (> 3650 days). |
| `INFY_week` | `NSE_EQ\|INE009A01021` | `weeks/1` | `2016-01-01..2025-12-01` | `200` | `519` | `2015-12-28..2025-12-01` | Multi-year single request works cleanly. |
| `INFY_month` | `NSE_EQ\|INE009A01021` | `months/1` | `2016-01-01..2025-12-01` | `200` | `120` | `2016-01-01..2025-12-01` | Multi-year single request works cleanly. |
| `INFY_1m` | `NSE_EQ\|INE009A01021` | `minutes/1` | `2025-11-25..2025-12-05` | `200` | `3,375` | `2025-11-25..2025-12-05` | Intraday `1–15m` limited to **1 month / request** (`28d` safe chunk). |
| `INFY_5m (31d)` | `NSE_EQ\|INE009A01021` | `minutes/5` | `2026-11-08..2026-12-08` | `200` | `1,518` | `2026-11-08..2026-12-08` | Intraday starts Jan 2022 (`5m_2021` -> `200` with `0` bars; `5m_2022` -> `825` bars). |
| `INFY_5m (35d)` | `NSE_EQ\|INE009A01021` | `minutes/5` | `2025-11-01..2025-12-05` | `400` | `0` | — | `UDAPI1148 Invalid date range`. |
| `INFY_15m (30d)` | `NSE_EQ\|INE009A01021` | `minutes/15` | `2026-11-09..2026-12-08` | `200` | `502` | `2026-11-09..2026-12-08` | `35d` -> `400 UDAPI1148`; use `28d` chunks. |
| `INFY_30m` | `NSE_EQ\|INE009A01021` | `minutes/30` | `2025-11-03..2025-12-05` | `200` | `312` | `2025-11-03..2025-12-05` | Intervals `>15m` allow up to **1 quarter (90d)** per request. |
| `INFY_60m (89d)` | `NSE_EQ\|INE009A01021` | `hours/1` | `2026-09-11..2026-12-08` | `200` | `408` | `2026-09-11..2026-12-08` | `89d` succeeds; `95d` returns `400 UDAPI1148`. Use `85d` chunks. |
| `NIFTY50_idx_day` | `NSE_INDEX\|Nifty 50` | `days/1` | `2017-01-01..2026-12-08` | `200` | `2,462` | `2017-01-02..2026-12-08` | Full index history; `oi=0`. |
| `NIFTY200_idx_day` | `NSE_INDEX\|Nifty 200` | `days/1` | `2017-01-01..2026-12-08` | `200` | `2,936` | `2017-01-02..2026-12-08` | **Anomaly detected:** Upstox returns `474` duplicate dates in 2017–2018 (`00:00` + `09:15`, `316` identical, `158` minor diffs <= 0.05 pts); requires quarantine + canonical resolution! |
| `INDIA_VIX_day` | `NSE_INDEX\|India VIX` | `days/1` | `2017-01-01..2026-12-08` | `200` | `2,461` | `2017-01-02..2026-12-08` | Clean OHLC series; `volume=0, oi=0`. |
| `MCX_GOLD_FUT` | `MCX_FO\|578629` | `days/1` | `2025-01-01..2026-12-08` | `200` | `115` | `2026-07-01..2026-12-08` | Active Dec-26 contract (`lot=10`), real `oi=25,183`. |
| `MCX_CRUDE_FUT` | `MCX_FO\|576264` | `days/1` | `2025-01-01..2026-12-08` | `200` | `81` | `2026-08-17..2026-12-08` | Active Dec-26 contract (`lot=100`), real `oi=8,072`. |
| `NCD_USDINR_FUT` | `NCD_FO\|1255` | `days/1` | `2026-01-01..2026-12-08` | `200` | `110` | `2026..2026-12-08` | Monthly Dec-26 contract active (`weekly` contracts had 0 volume/bars). |
| `NSE_FO_INFY_FUT` | `NSE_FO\|59001` | `days/1` | `2025-01-01..2026-12-08` | `200` | `47` | `2026-09-30..2026-12-08` | Active near contract (`lot=400`), real `oi=70,838,400`. |

---

## 2. Corporate Action Adjustment Basis Discovery (Critical Finding)

Cross-checking `INFY` (`INE009A01021`) across Upstox V3 `days/1` and official NSE Equity BhavCopy (`cm31AUG2018bhav.csv.zip`, `cm05SEP2018bhav.csv.zip`) around INFY's `1:1` bonus (`ex-date 2018-09-04`):

| Date | NSE Official BhavCopy (`Raw`) Close / Open / Vol | Upstox V3 Daily Close / Open / Vol | Relationship |
|---|---|---|---|
| `2018-08-31` (pre-bonus) | `1441.10` / `1425.10` / `5,437,932` | `720.55` / `712.55` / `10,875,864` | **Exact `1/2` price & `2x` volume split/bonus adjustment** |
| `2018-09-05` (post-bonus) | `729.90` / `741.95` / `8,658,978` | `729.90` / `741.95` / `8,658,978` | **Exact match to the paisa** |
| `2026-12-08` | NSE UDiFF CM BhavCopy close | `1228.90` | **Synchronized** |

**Contract Rule Applied:** Upstox V3 historical equity series are **`vendor-adjusted` (split/bonus adjusted, regular cash dividend unadjusted)**. QuantDesk stores them tagged `vendor-adjusted` and explicitly forbids re-applying `share_multiplier` on top of Upstox series to eliminate double-adjustment corruption.

---

## 3. Upstox Instrument Masters & NSE/Macro Auxiliary Sources

| Source | Endpoint / Asset | Verified Output | Notes |
|---|---|---|---|
| **Upstox NSE Master** | `https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz` | `89,441` instruments (`NSE_EQ`: 9,955, `NSE_FO`: 39,822, `NCD_FO`: 9,706, `NSE_INDEX`: 139, `NSE_COM`: 29,819) | Maps `200/200` Nifty 200, `50/50` Nifty 50, `100/100` Nifty 100, `500/500` Nifty 500 cleanly (`0` unmapped). |
| **Upstox MCX / BSE Masters** | `MCX.json.gz` / `BSE.json.gz` | `17,809` MCX contracts + `30,988` BSE instruments | Full lot size, tick size, expiry, multiplier metadata. |
| **NSE `EQUITY_L.csv`** | `nsearchives.nseindia.com/content/equities/EQUITY_L.csv` | `2,644` listed equities | Official listing date, face value, paid-up value, ISIN. |
| **NSE Index Constituents** | `nsearchives.nseindia.com/content/indices/ind_nifty{50,100,200,500}list.csv` | Exact `50`, `100`, `200`, `500` constituents + official NSE Industry | Current snapshot; historical backfill labeled `SURVIVORSHIP BIAS PRESENT`. |
| **NSE Daily Archives (`ind_close_all`, `BhavCopy_NSE_CM`, `sec_bhavdata_full`)** | `nsearchives.nseindia.com/...` | `HTTP 200` back through `2016-01-01` | Verifies historical NSE open sessions (calendars), official closing prices for cross-source reconciliation, and **real delivery % (`DELIV_PER`)**. |
| **NSE F&O BhavCopy + Participant OI** | `nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_...` & `nsearchives.nseindia.com/content/nsccl/fao_participant_oi_...` & `fii_stats_...` | `HTTP 200` (`39,760` contract rows/day; historical `foDDMMMYYYYbhav.csv.zip` back to 2023+) | Supplies **historical futures OI, change in OI, basis, rollover, and FII/DII client participant flows** without needing `UDAPI1149`. |
| **FRED Official CSVs** | `fred.stlouisfed.org/graph/fredgraph.csv?id={DEXINUS,DCOILBRENTEU,DGS10,DTWEXBGS}` | `HTTP 200`, `~2,850` daily observations (`2016-01-01..2026-12-07`) | Real `USDINR`, `BRENT`, `US10Y`, `DXY` broad proxy. |
| **Yahoo Finance v8 Events/Macro** | `query1.finance.yahoo.com/v8/finance/chart/{GC=F,SI=F,DX-Y.NYB,*.NS}` | `HTTP 200`, `~2,470–3,040` daily bars (`10y`), splits + dividends | Real `GOLD`, `SILVER`, `DXY` spot/futures indices + historical NSE splits & ex-dividend dates. |
| **Unavailable Without External Purchase/Upload** | NSE point-in-time constituent churn prior to saved seed; statutory pre-announcement consensus EPS estimates (`S16`). | Explicitly `NEEDS DATA` | Never fabricated; `NEEDS_OPTIONAL_DATA` displays exact required schema & import format. |
