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
- Workstation storage (`workstation/data.py` + `workstation/data_layer/`): DuckDB migrations (`001_initial`, `002_institutional_foundation`), immutable `raw_receipts/`, partitioned Parquet under `snapshots/provider=.../segment=.../date=.../` (plus flat compatibility link), PIT `available_at <= decision_time` joins, and `QUANTDESK_HOME` (default `private-data/workstation`). Existing tests monkeypatch `workstation.data.ROOT`, so `data_layer/store.py:get_root()` resolves `workstation.data.ROOT` dynamically.
- Workstation execution (`workstation/engine/kernel.py`, `replay.py`, `costs.py`, `metrics.py`, `capacity.py`, `parity.py`): `replay.py` delegates to the shared Decimal/paise-safe `kernel.py`; `event` and `vectorised` modes share full parity across fills, positions, cash, fees, NAV, and risk events. `workstation/api.py` hashes all engine & strategy modules into `VERSION`.
- Adding a new workstation strategy requires explicit registration in `workstation/api.py` and an engine adapter in `workstation/engine/` (`workstation/README.md`).
- `workstation/upstox_feed.py` shares `private-data/market-replay.sqlite` and reuses `src/quantdesk/data/{credentials,universe,upstox}.py` and `src/quantdesk/market_replay.py`.

**Why:** Violating PIT visibility, integer/deterministic fill parity, or `api.py` strategy registration breaks core correctness guarantees or silently diverges between event and vectorised backtests.
**How to apply:** Whenever editing `src/quantdesk/` or `workstation/engine/`, preserve lookahead isolation (`PITView`), integer/next-open accounting, and event/vectorised parity tests (`workstation/tests/test_m1.py`).
**Related:** [[project-overview]], [[data-and-acceptance-gates]]
