# Institutional QuantDesk progress

## Preflight & Session Scope (2026-12-09)
- Workspace: `/home/kali/Videos/solid-sniffle`
- Remote `origin`: `https://github.com/adrsh-raj/solid-sniffle.git`
- Session Scope (Section 0A): **ONLY P1–P2** executed and verified in this session; P3–P10 deferred to subsequent sessions.
- Gravitas status: Core skill active at `.agents/skills/gravitas/` + memory at `GRAVITAS_MEMORY.md` / `.gravitas/memory/`; `agy` CLI not installed on PATH (native bundle built at `/home/kali/Gravitas/dist/gravitas-antigravity`).
- Baseline on `b0f8702`: `11/11` core `unittest`, `8/8` workstation `unittest`.

## Phase Status

| Phase | Status | Notes / Evidence |
|---|---|---|
| P1 Foundation | VERIFIED | Schemas/protocols, DuckDB migrations, partitioned Parquet, raw receipts, quality/duplicate conflict checks, PIT joins & membership, Upstox-sourced NSE 2026 calendar, 19-sector taxonomy, linkage graph, scope resolution, deterministic synthetic generator, job queue & trial registry, Kite Retry-After hardening, plus Upstox institutional adapters (`holidays`, `india_vix`, ISIN `corporate_actions`, `fundamentals` with `pit_filing_timestamp_verified=False`, `5m` intraday, `expired_fno_probe`). Evidence: `docs/evidence/P01/tests.txt`, `docs/evidence/P02/upstox_live_sync.txt`, `docs/evidence/P02/tests.txt` |
| P2 Engine | VERIFIED | Shared Decimal/paise accounting kernel (`workstation/engine/kernel.py`), India illustrative + live Upstox DP4A/charges calibrated schedules (`upstox_delivery`, `upstox_intraday`, `upstox_futures` in `costs.py`), full event/vector parity + no-lookahead detector (`parity.py`), short-leg policy enforcement (`LONG_ONLY`, `INTRADAY`, `FUTURES`), capacity curves (`capacity.py`), comprehensive metrics/trade analytics (`metrics.py`), static live-order scan, API endpoints. Evidence: `docs/evidence/P02/tests.txt` (`11/11` core, `29/29` workstation unittest, `21/21` pytest, `ruff` clean, `tsc` clean) |
| P3 Signal Lab | NOT DONE | Next phase to implement (`research_lab`: IC/ICIR/decay/quantiles/orthogonalisation/combination/fundamental law) |
| P4 S1–S20 | NOT DONE | Implement after P3 in dependency order (`S09`, `S07`, `S08` first; `S06` after `S09`; `S20` last) |
| P5 Portfolio and Risk | PARTIAL | Existing `src/quantdesk/riskgate.py` basic gates only; institutional P5 not started |
| P6 Validation | PARTIAL | Existing `src/quantdesk/research.py` walk-forward/holdout only; institutional P6 not started |
| P7 Comparison | NOT DONE | Deferred |
| P8 Investment Committee | PARTIAL | Existing `src/quantdesk/governance.py` reconciliation only; institutional P8 not started |
| P9 Terminal | PARTIAL | Existing M1 React workstation (`workstation/frontend/`) only; institutional P9 starts after P1–P8 |
| P10 Hardening | NOT DONE | Deferred until P1–P9 complete |

## Exact Commands to Verify P1–P2 & Resume at P3
```bash
# Re-verify P1–P2 + Upstox baseline in next session:
PYTHONPATH=src python3 -m unittest discover -s tests -v
workstation/.venv/bin/python -m unittest discover -s workstation/tests -v
workstation/.venv/bin/python -m pytest workstation/tests/test_p1_foundation.py workstation/tests/test_p2_engine.py workstation/tests/test_upstox_institutional.py -v
workstation/.venv/bin/ruff check workstation/schemas.py workstation/data.py workstation/history.py workstation/jobs.py workstation/api.py workstation/upstox_feed.py workstation/data_layer workstation/engine workstation/tests/test_p1_foundation.py workstation/tests/test_p2_engine.py workstation/tests/test_upstox_institutional.py
(cd workstation/frontend && ./node_modules/.bin/tsc --noEmit)

# Next session prompt scope edit (Section 0A):
# Set SESSION SCOPE to P3-P4 (or P3-P5) and install remaining statistical/optimization packages
# (`statsmodels`, `scikit-learn`, `cvxpy`, `hmmlearn`, `arch`) into workstation/.venv before starting P3-P5.
```
