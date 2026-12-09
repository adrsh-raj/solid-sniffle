---
type: project
name: data-and-acceptance-gates
description: Rehearsal, peer-pods, market-replay commands, and provenance/IST rules
created: 2026-12-09
updated: 2026-12-09
---

Acceptance pipelines and data-provenance rules in `solid-sniffle`:
- Offline synthetic rehearsal (`README.md`):
  `PYTHONPATH=src python3 -m quantdesk.demo private-data/rehearsal`
  `PYTHONPATH=src python3 -m quantdesk.research private-data/rehearsal/manifest.json --registry private-data/trials.sqlite > private-data/report.json`
- Historical market replay (`data/market-replay.md`):
  `PYTHONPATH=src python3 -m quantdesk.market_replay archive > gold-and-usdinr.json`
  `PYTHONPATH=src python3 tests/market/check_archive.py`
- Peer pods study (`data/peer-pods.md`, `configs/pods.toml`, requires `requirements-pods.txt`: `numpy>=1.26,<3`, `scipy>=1.11,<2`):
  `PYTHONPATH=src python3 -m quantdesk.pods > peer-pods.json`
  `PYTHONPATH=src python3 tests/market/check_pods.py`
  Keep `data/peer-study-results.json` and pinned blob hashes intact unless intentionally re-baselining a study; holdout locks bind to dataset/config fingerprints in the registry.
- Provenance constraints: Upstox daily candles do NOT establish historical Nifty 200 membership or corporate-action availability (`available_at`); a later backfill cannot prove past decision-time visibility. Workstation CSV/Parquet timestamps without offsets are interpreted as `Asia/Kolkata` (IST).
- Upstox institutional adapters (`workstation/data_layer/upstox_institutional.py`): Live sync supports `/v2/market/holidays` (2026 only), `/v2/market/timings`, `/v2/charges/brokerage` (`upstox_delivery`, `upstox_intraday`, `upstox_futures` stored in `upstox_charges_calibrated`), `/v3/historical-candle` for `INDIA_VIX` daily & `NSE_EQ` intraday (`5m`), `/v2/fundamentals/{isin}/corporate-actions`, and `/v2/fundamentals/{isin}/*` (which MUST keep `pit_filing_timestamp_verified=False` because period strings lack exact filing timestamps). `/v2/expired-instruments/expiries` returns HTTP 401 `UDAPI1149` without Upstox Plus; `fii_dii`, `results_calendar`, `macro`, and `constituent_history` remain `NEEDS DATA`.
- Note on local untracked root outputs: `gold-and-usdinr.json` and `jan-2025-replay.json` in repo root are local replay artifacts (not part of tracked source).

**Why:** Prevents conflating synthetic/fixed-basket diagnostics with survivorship-free historical evidence, and keeps pinned acceptance artifacts reproducible.
**How to apply:** Run the corresponding acceptance command after modifying `market_replay.py`, `pods.py`, `research.py`, or `data/` ingest modules, and verify `available_at` / IST handling on any data loader change.
**Related:** [[architecture-and-boundaries]], [[tooling-and-environment]]
