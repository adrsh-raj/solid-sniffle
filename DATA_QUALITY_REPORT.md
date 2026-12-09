# QuantDesk — Market Data Quality, Quarantine & Cross-Source Reconciliation Report (`DATA_QUALITY_REPORT.md`)

**Verification Date:** 2026-12-09 / 2026-12-10 IST  
**Branch:** `feat/quantdesk-institutional`  
**Audit Scope:** Partitioned Parquet store (`private-data/market/ohlcv/`), `data_quarantine`, `data_reconciliation_log`, `corporate_actions`, `calendar_registry`, and DuckDB catalog (`private-data/workstation/catalog.duckdb`)

---

## 1. Quarantine & Anomaly Handling (`data_quarantine`: `1,501` records)

Rather than silently discarding provider defects, [`workstation/data_layer/market_store.py`](file:///home/kali/Videos/solid-sniffle/workstation/data_layer/market_store.py) inspects every incoming batch before Parquet persistence and records rejected or deduplicated rows in `data_quarantine`:

| Issue Type | Resolution Status | Count | Affected Instruments & Root Cause | Corrective Action Recorded |
|---|---|---:|---|---|
| `upstox_duplicate_session_timestamp` | `quarantined_secondary_timestamp` | **`1,500`** | `NIFTY100_IDX` (`500`), `NIFTY200_IDX` (`500`), `NIFTYAUTO_IDX` (`500`) across 2016–2018 where Upstox V3 returned dual daily timestamps (`00:00:00+05:30` settlement + `09:15:00+05:30` session open) on the same session date | Retained canonical `00:00` settlement bar; quarantined `09:15` duplicate |
| `invalid_ohlc_or_negative` | `quarantined_and_excluded` | **`1`** | `IDEA` (`2024-08-30 00:00:00+05:30`, `1d`) reported corrupted negative volume (`-81259413`) | Dropped corrupted bar prior to Parquet snapshot |

---

## 2. Independent Cross-Source Reconciliation (`data_reconciliation_log`: `50 / 50 MATCH`)

Upstox V3 normalized close prices were cross-checked against independent official **NSE Equity BhavData (`nse_cm_bhavdata`)** across **10 large-cap equities** over **5 NSE sessions (`2026-09-03..2026-09-09`)**:

- **Checked Symbols:** `AXISBANK`, `BHARTIARTL`, `HDFCBANK`, `ICICIBANK`, `INFY`, `ITC`, `LT`, `RELIANCE`, `SBIN`, `TCS`
- **Total Pairs Verified:** **`50`**
- **Exact Matches (`status = MATCH`):** **`50`** (`100%`)
- **Discrepancies (`MISMATCH`):** **`0`**
- **Maximum Absolute Percentage Difference (`MAX(ABS(pct_diff))`):** **`0.0%`**

---

## 3. Corporate Action Basis Verification & Anti-Double-Adjustment Rule

Empirical cross-verification between Upstox V3 daily series and official raw NSE CM BhavCopy around `INFY`'s `1:1` bonus (`ex-date 2018-09-04`, documented in [`DATA_PROVIDER_CAPABILITIES.md`](file:///home/kali/Videos/solid-sniffle/DATA_PROVIDER_CAPABILITIES.md#L53-L63)) established that Upstox V3 historical equities are **split/bonus-adjusted (`vendor-adjusted`)** while cash dividends are unadjusted in spot OHLC:

- **2018-08-31 (pre-bonus):** NSE Raw Close = `1441.10` / Vol = `5,437,932`; Upstox V3 Close = `720.55` / Vol = `10,875,864` (exact `0.5x` price / `2.0x` volume).
- **2018-09-05 (post-bonus):** Both sources match at Close = `729.90` / Vol = `8,658,978`.
- **Corporate Actions Catalog (`corporate_actions`):** `2,729` records indexed across `222` checked equity instruments (`2,613` `dividend` from `2016-12-09..2026-11-20` + `116` `split` from `2016-12-15..2026-11-30`).
- **Contract Guarantee:** All assembled equity snapshots are tagged `price_basis="vendor-adjusted"` with `has_actions=False` in simulation requests so [`kernel.py`](file:///home/kali/Videos/solid-sniffle/workstation/engine/kernel.py) never double-adjusts splits/bonuses on top of Upstox-adjusted bars.

---

## 4. Exchange Calendar Coverage (`calendar_registry`: `11` Verified Years)

Expanded from 2026-only coverage to **11 consecutive verified NSE calendars (`NSE_EQUITY_2016_V1` through `NSE_EQUITY_2026_V1`)**, verified against actual NSE session closures and recorded Muhurat/special trading sessions without assuming all weekdays are open:

| Calendar ID | Sessions | Holidays | Verified Special Trading Sessions | Status |
|---|---:|---:|---|---|
| `NSE_EQUITY_2016_V1` | `247` | `15` | `2016-10-30` | `VERIFIED` |
| `NSE_EQUITY_2017_V1` | `248` | `12` | `—` | `VERIFIED` |
| `NSE_EQUITY_2018_V1` | `246` | `15` | `—` | `VERIFIED` |
| `NSE_EQUITY_2019_V1` | `245` | `17` | `2019-10-27` | `VERIFIED` |
| `NSE_EQUITY_2020_V1` | `252` | `12` | `2020-02-01`, `2020-11-14` | `VERIFIED` |
| `NSE_EQUITY_2021_V1` | `248` | `13` | `—` | `VERIFIED` |
| `NSE_EQUITY_2022_V1` | `248` | `12` | `—` | `VERIFIED` |
| `NSE_EQUITY_2023_V1` | `246` | `15` | `2023-11-12` | `VERIFIED` |
| `NSE_EQUITY_2024_V1` | `249` | `16` | `2024-01-20`, `2024-03-02`, `2024-05-18` | `VERIFIED` |
| `NSE_EQUITY_2025_V1` | `249` | `13` | `2025-02-01` | `VERIFIED` |
| `NSE_EQUITY_2026_V1` | `248+` | `22` *(official)* | Registered from `GET /v2/market/holidays` | `VERIFIED` |

All assembled central-store datasets carry `calendar_state = "VERIFIED"`, `calendar_verified_for_acceptance = True`, timezone `Asia/Kolkata`, and deterministic dataset ID SHA-256 hashes.

---

## 5. Known Quality Boundaries Disclosed by the Platform

1. **Zero-Volume Spot Indices:** Upstox spot indices (`NSE_INDEX|*`) carry `volume = 0` and `oi = 0`. [`kernel.py`](file:///home/kali/Videos/solid-sniffle/workstation/engine/kernel.py#L319) enforces `zero_volume_no_fill` (`ADV = 0`), producing `0` fills when attempting direct execution on spot index bars (`Test C2`, `Test G1`). Liquid NSE ETFs such as `NIFTYBEES` (`Test G2`: `190` fills) provide real tradable volume.
2. **Survivorship Bias on Historical Index Scopes:** Multi-symbol equity universes built from current NSE constituent lists (`NIFTY50`, `NIFTY100`, `NIFTY200`, `NIFTY500`) display persistent UI badge `SURVIVORSHIP RISK` and block unbiased PIT validation claims.
3. **Late-Listing Truncation:** Post-2016 IPOs (`VAML`, `ICICIAMC`, `MEESHO`, etc.) start cleanly from their exchange listing session; common overlapping dates (`122` for full 200-stock intersection due to `VAML`) vs per-stock available history are disclosed explicitly in scope assembly metadata.
