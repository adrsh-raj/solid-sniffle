# QuantDesk assumptions

- Extend existing `workstation` and `src/quantdesk` rather than replace them (`workstation/` hosts the unified institutional data/engine/API layers alongside stdlib `src/quantdesk/`, avoiding parallel disconnected demos).
- Upstox ingestion remains primary; Kite Connect is optional and historical-only (`workstation/history.py`).
- Research and paper testing only; no broker order placement or routing anywhere in the repository.
- Synthetic fixtures are explicitly labelled (`synthetic: true` / `SYNTHETIC`) and cannot establish investable edge; no automatic fallback from real to synthetic data occurs.
- Historical membership, corporate actions, availability timestamps, and statutory costs require provenance evidence; missing inputs block dependent research rather than silently faking results.
- Session scope (2026-12-09 continuous execution override): Replaced prior P1–P2 boundary per explicit directive (`SESSION_SCOPE = P1_P2_VERIFICATION_AND_P3_TO_P10`, `CONTINUOUS_EXECUTION = TRUE`, `STOP_AFTER_PHASE = FALSE`, `RESEARCH_AND_PAPER_ONLY = TRUE`). Stay on `feat/quantdesk-institutional` and push verified phase commits there without merging into `main` without separate authorization.
- Dependencies (2026-12-09): Installed all Section 3 analytical, optimisation, statistical, hypothesis, PDF, and Playwright E2E dependencies into Python 3.11 `workstation/.venv` and persisted them in `workstation/requirements.txt` and `workstation/requirements-dev.txt`; `src/quantdesk` remains dependency-minimal (stdlib core + optional `numpy`/`scipy` for `pods`).
- NSE calendar & India cost schedules: The built-in NSE holiday/special-session calendar includes explicit source/version metadata (`NSE_EQUITY_2026_V1` covering 2026 via Upstox `/v2/market/holidays`) and emits warnings outside covered dates; `india_delivery`, `india_intraday`, and `india_futures` remain flagged `"illustrative"`, while `upstox_delivery`, `upstox_intraday`, and `upstox_futures` reflect DP4A defaults or live calibrated `/v2/charges/brokerage` responses persisted in DuckDB (`upstox_charges_calibrated`).
- Upstox API institutional boundaries (2026-12-09):
  - Holidays endpoint covers 2026 only; pre-2026 backtests still require a user-supplied calendar CSV for verified holiday gaps.
  - Fundamentals endpoint (`/v2/fundamentals/{isin}/*`) returns period labels (e.g., `"Sep 2026"`, `"Mar 2026"`) without exact statutory filing timestamps, so `pit_filing_timestamp_verified` is recorded as `False` and historical PIT claims on Upstox fundamentals are blocked/warned.
  - Expired F&O endpoint (`/v2/expired-instruments/expiries`) returns HTTP `401` (`UDAPI1149` — Upstox Plus plan required) on the current token, so `expired_fno_chain` stays `NEEDS DATA`.
  - Daily market-wide `fii_dii` flows, consensus `results_calendar` surprises, `macro` (US10Y/DXY/Brent), and historical `constituent_history` adds/drops are not provided by Upstox API and remain `NEEDS DATA`.
- Identical vs conflicting duplicates: Existing M1 test `test_import_formats_cache_and_validation` requires duplicate uploads to return HTTP 422 by default (`deduplicate_identical=False`); opting into `deduplicate_identical=True` deduplicates identical rows with a count report while conflicting duplicates always fail ingestion.
- No phase is accepted without executable test evidence captured after final edits.
