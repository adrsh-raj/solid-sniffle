# QuantDesk — Pre-Acquisition Data Inventory Audit (`DATA_INVENTORY.md`)

**Audit Date:** 2026-12-09 IST  
**Branch:** `feat/quantdesk-institutional` (`746bfec`)  
**Workspace:** `/home/kali/Videos/solid-sniffle`

---

## 1. Executive Summary of Pre-Acquisition State

1. **Primary Workstation DuckDB Catalog (`private-data/workstation/catalog.duckdb`):** Contained **5** registered datasets (`4` real Upstox snapshots, `1` synthetic demo) and **0** entries in `instruments`, `membership_intervals`, `calendar_registry`, `fee_schedule_registry`, and `dataset_capabilities`.
2. **Root Cause of Single-Stock Default (`INFY 5m`):** [`GET /api/datasets`](file:///home/kali/Videos/solid-sniffle/workstation/api.py#L284-L294) ordered rows `ORDER BY id`, placing `0ed62b3fafc561` (`Upstox · INFY · 5m · 2026-12-01–2026-12-08`, `454` bars, `1` symbol) at index `[0]`. The frontend automatically selected `datasets[0]`, causing all multi-symbol strategies (`S01`–`S08`, `S11`, `S17`, `S19`) to report `NEEDS DATA`.
3. **Preserved Archives Available Locally:**
   - `private-data/market-replay.sqlite`: **197** raw HTTP receipts (`194` Upstox V3 daily equity responses covering `2025-01-01..2025-01-31` totaling `4,462` candles, plus `3` GitHub raw CSV receipts for commodity/currency replay).
   - `private-data/nifty200.sqlite`: **2** constituent observations (`seed` from `data/nifty200-seed.csv` and `official` from `nsearchives.nseindia.com/content/indices/ind_nifty200list.csv`), `400` member rows (`200` per snapshot). Diff shows `2` same-ISIN renames (`LTIM -> LTM` on `INE214T01019`, `TATAMOTORS -> TMPV` on `INE155A01022`) and `24` constituent additions/removals between snapshots.
   - `private-data/workstation/` total size pre-acquisition: `9.97 MB` DuckDB + Parquet snapshots; total `private-data/` disk footprint `14.75 MB`.
4. **Saved Credentials Status (Non-Secret Verification):**
   - [`src/quantdesk/data/credentials.py`](file:///home/kali/Videos/solid-sniffle/src/quantdesk/data/credentials.py) located a saved owner-only Upstox token file (`~/.config/quantdesk/upstox-token`, length `337` chars).
   - `/v2/user/profile` returned `HTTP 401 UDAPI1221` (static-IP lock for account/order profile APIs), whereas **authenticated `/v3/historical-candle/...`, `/v2/fundamentals/.../corporate-actions`, `/v2/market/holidays`, and Upstox CDN instrument masters all operate cleanly (`HTTP 200`)**.

---

## 2. Existing Datasets Found in `private-data/workstation/catalog.duckdb`

| Dataset ID (prefix) | Name | Provider / Source | Synthetic | Frequency | Symbols | Rows | Date Range | Adjustment |
|---|---|---|---|---|---|---|---|---|
| `0ed62b3fafc561` | `Upstox · INFY · 5m · 2026-12-01–2026-12-08` | `upstox` (`NSE_EQ`) | `False` | `5m` | `1` (`INFY`) | `454` | `2026-12-01..2026-12-08` | `raw` |
| `37a144f09a4020` | `Upstox · India VIX · 2025-01-01–2026-12-08` | `upstox` (`NSE_INDEX`) | `False` | `1d` | `1` (`INDIA_VIX`) | `480` | `2025-01-01..2026-12-08` | `raw` |
| `41597d71c47049` | `Upstox · Nifty 50 · all members · 2025-01-01–2025-01-31` | `upstox` (`NSE_EQ`) | `False` | `None` (1d) | `50` | `1,150` | `2025-01-01..2025-01-31` | `unknown` |
| `4721d7bd0d4b3d` | `Synthetic demo · seed 314159` | `synthetic` | `True` | `None` (1d) | `1` (`DEMO`) | `180` | `2024-01-01..` | `raw` |
| `f3e47502ced47b` | `Upstox · Nifty Midcap 150 · Capital Goods · 2025-01-01–2025-01-31` | `upstox` (`NSE_EQ`) | `False` | `None` (1d) | `16` | `368` | `2025-01-01..2025-01-31` | `unknown` |

---

## 3. Infrastructure & Data Gaps Identified Prior to Remediation

| Area | Audit Finding | Impact Before Fix |
|---|---|---|
| **Daily Multi-Year Equities** | Only 23 sessions (`2025-01-01..2025-01-31`) cached for Nifty 50 & 16 Capital Goods stocks; 134 Nifty 200 constituents have 0 historical bars in workstation; multi-year `2016–2026` history absent. | Insufficient history (< `warmup_bars` 25–65) for all multi-symbol strategies (`S01–S08`, `S11`, `S17`, `S19`, `S20`). |
| **Instrument Master & Taxonomy** | `instruments` table empty (`0` rows); no ISIN/rename tracking or GICS->19-sector mapping loaded in DuckDB. | Sector-neutral strategies (`S01`, `S03`, `S04`, `S19`) fell back to substring symbol heuristics (`"BANK" in sym`). |
| **Benchmark & Sector Indices** | Zero sector indices (`Nifty IT`, `Nifty Bank`, etc.) or `Nifty 50`/`Nifty 200`/`Nifty 500` index series loaded in DuckDB. | No market/sector benchmark comparison or breadth index proxy. |
| **Historical NSE Calendars** | Built-in `NSE_EQUITY_2026_V1` covers 2026 only; `calendar_registry` empty (`0` rows). | Any pre-2026 historical backtest triggered `UNVERIFIED CALENDAR`. |
| **Corporate Action Adjustment Tagging** | [`upstox_feed.py`](file:///home/kali/Videos/solid-sniffle/workstation/upstox_feed.py#L237) labeled Upstox daily bars as `"unknown"`; empirical verification vs `cm31AUG2018bhav.csv.zip` proved Upstox equity bars are split/bonus adjusted (`720.55 == 1441.10 / 2`) while dividends remain unadjusted in price. | Risk of mislabeling or double-adjusting split/bonus events. |
| **Cross-Asset / Macro / Flows / F&O** | `USDINR`, `Brent`, `US10Y`, `DXY`, `Gold`, `Silver`, `FII/DII`, historical `F&O OI` (`S14`), and `delivery_pct` (`S11`) not loaded. | `S14`, `S15`, `S16`, `S17`, `S18` blocked on `NEEDS DATA`. |
| **Frontend State & Scope Routing** | Research `scopeType` (`SECTOR`, `NIFTY_200`, etc.) did not assemble multi-symbol queries from a central store; changing `primaryStrategy` left prior `activeRun` results visible without a stale banner (`S19` showing `Channel breakout` results). | Could not run multi-symbol research across central market data without manual single-file imports. |
