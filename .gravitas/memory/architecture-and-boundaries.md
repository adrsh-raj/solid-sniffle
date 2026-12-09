---
type: project
name: architecture-and-boundaries
description: PITView/RiskGate separation, workstation DuckDB/Parquet & replay engine invariants
created: 2026-12-09
updated: 2026-12-09
---

Key architectural invariants documented in `ARCHITECTURE.md` and `workstation/README.md`:
- Research separation: `data`/`universe` -> `PITView` (`src/quantdesk/data/panel.py`, rejects future observations and unverified availability) -> `alpha` -> portfolio construction -> `riskgate` (independent veto, alpha has no broker interface) -> `execution` -> `governance` (`FIXTURE_ONLY` for synthetic, `SHADOW_REVIEW` / `RETIRE_OR_REVIEW` for reconciled historical/paper runs).
- Accounting precision: core research (`src/quantdesk/execution.py`, `research.py`, `pod_review.py`) uses integer-paisa cash reconciliation; splits/bonuses (`shares_per_old`) and dividends (`cash_per_old`) must reconcile to the paisa.
- Workstation storage (`workstation/data.py`): stores content-hashed Parquet snapshots and `catalog.duckdb` under `QUANTDESK_HOME` (default `private-data/workstation`).
- Workstation execution (`workstation/engine/replay.py`, `workstation/strategies/ma.py`): `event` and `vectorised` modes must remain identical (next-open execution, integer share sizing, zero-volume bars skip fills, final open position marked at close). `workstation/api.py` hashes `engine/replay.py` and `strategies/ma.py` into `VERSION`.
- Adding a new workstation strategy requires explicit registration in `workstation/api.py` and an engine adapter in `workstation/engine/` (`workstation/README.md`).
- `workstation/upstox_feed.py` shares `private-data/market-replay.sqlite` and reuses `src/quantdesk/data/{credentials,universe,upstox}.py` and `src/quantdesk/market_replay.py`.

**Why:** Violating PIT visibility, integer/deterministic fill parity, or `api.py` strategy registration breaks core correctness guarantees or silently diverges between event and vectorised backtests.
**How to apply:** Whenever editing `src/quantdesk/` or `workstation/engine/`, preserve lookahead isolation (`PITView`), integer/next-open accounting, and event/vectorised parity tests (`workstation/tests/test_m1.py`).
**Related:** [[project-overview]], [[data-and-acceptance-gates]]
