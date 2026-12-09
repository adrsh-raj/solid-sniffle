# QuantDesk Institutional Architecture (P1–P2)

## Module Dependency Graph

```mermaid
flowchart TD
  Schemas[workstation/schemas.py] --> DataLayer[workstation/data_layer/*]
  Schemas --> Jobs[workstation/jobs.py]
  Schemas --> Engine[workstation/engine/*]
  DataLayer --> DataFacade[workstation/data.py]
  DataFacade --> UpstoxFeed[workstation/upstox_feed.py]
  DataFacade --> History[workstation/history.py]
  DataLayer --> Jobs
  Strategies[workstation/strategies/*] --> Kernel[workstation/engine/kernel.py]
  Costs[workstation/engine/costs.py] --> Kernel
  Kernel --> Replay[workstation/engine/replay.py]
  Kernel --> Parity[workstation/engine/parity.py]
  Kernel --> Capacity[workstation/engine/capacity.py]
  Metrics[workstation/engine/metrics.py] --> Kernel
  Basket[workstation/engine/basket.py] --> API[workstation/api.py]
  DataFacade --> API
  Jobs --> API
  Replay --> API
  Capacity --> API
```

Layer boundaries (Section 18.3):
- `workstation/schemas.py`: Canonical Pydantic v2 schemas and runtime `Protocol` definitions (`DataAdapter`, `SignalPlugin`, `OptimizerPlugin`, `CostModelPlugin`, `RiskRulePlugin`, `ReportPlugin`). Rejects `NaN`/`Inf` at all boundaries.
- `workstation/data_layer/`:
  - `store.py`: DuckDB transactional migrations (`001_initial`, `002_institutional_foundation`), immutable `raw_receipts/`, and partitioned Parquet (`snapshots/provider=.../segment=.../date=.../`).
  - `calendar.py`: Sourced NSE/MCX/CDS 2026 holiday & special-session calendar (`NSE_EQUITY_2026_V1`), custom CSV calendar parser, and explicit out-of-coverage warnings.
  - `quality.py`: OHLC bounds, duplicate conflict detection (conflicting keys always fail; identical keys optionally deduplicate with report), stale-price & unexplained-outlier checks, unsupported corporate action blocking.
  - `pit.py`: Point-in-time `available_at <= decision_time` joins, future-request rejection, and historical `MembershipInterval` evaluation with survivorship bias warnings.
  - `reference.py`: Editable 19-sector Indian market taxonomy, economic linkage graph, multi-scope resolution across historical dates, and `AVAILABLE` / `NEEDS DATA` capability matrix.
  - `upstox_institutional.py`: Read-only Upstox API v2/v3 adapters for live market holidays/timings, `/v2/charges/brokerage` fee calibration, India VIX historical candles, ISIN corporate actions & company fundamentals (explicit `pit_filing_timestamp_verified=False`), intraday minute bars, and expired-F&O entitlement probing (`UDAPI1149`).
  - `synthetic.py`: Deterministic planted-effect and null-random-walk generator tagged `SYNTHETIC`.
- `workstation/jobs.py`: Bounded thread-pool job queue (`queued`/`running`/`succeeded`/`failed`/`cancelled`) with cooperative cancellation (never publishes cancelled results) and startup crash recovery, plus persistent `trial_registry`.
- `workstation/engine/`:
  - `costs.py`: Effective-dated India cost schedules (`zero`, illustrative `india_*`, and live Upstox-calibrated `upstox_delivery`, `upstox_intraday`, `upstox_futures`) plus slippage models (`none`, `fixed_bps`, `half_spread`, `volatility_scaled`, `sqrt_impact`).
  - `kernel.py`: Single shared execution/accounting kernel enforcing causal execution clock, trailing ADV sizing, fill-bar participation cap, Decimal/paise cash + assets - liabilities == NAV identity, corporate action causality, and short-leg policies (`LONG_ONLY`, `INTRADAY`, `FUTURES`).
  - `replay.py`: Backward-compatible facade over `kernel.py`.
  - `parity.py`: Full event-vs-vector parity verification and future-mutation look-ahead detector.
  - `capacity.py`: Days-to-liquidate and ascending-AUM capacity curves.
  - `metrics.py`: Return, risk, ratio, trade analytics (`MAE`/`MFE`, streaks, breakdowns), and benchmark statistics with `None` + `undefined_reason`.

## API Examples (P1–P2)

- **Generate synthetic dataset:**
  ```bash
  curl -s -X POST http://127.0.0.1:8767/api/datasets/synthetic \
    -H 'Content-Type: application/json' \
    -d '{"seed": 314159, "periods": 180, "mode": "planted_trend"}'
  ```
- **Query causal point-in-time bars:**
  ```bash
  curl -s "http://127.0.0.1:8767/api/datasets/<dataset_id>/as-of?decision_time=2024-03-01T16:00:00%2B05:30"
  ```
- **Run backtest with India delivery costs, sqrt impact slippage, and full analytics:**
  ```bash
  curl -s -X POST http://127.0.0.1:8767/api/runs \
    -H 'Content-Type: application/json' \
    -d '{"dataset":"<dataset_id>","symbol":"SYN_BANK_A","cost_model":"india_delivery","slippage_model":"sqrt_impact","impact_bps":15,"participation_cap":0.1,"include_analytics":true}'
  ```
- **Compute AUM capacity curve:**
  ```bash
  curl -s -X POST http://127.0.0.1:8767/api/capacity \
    -H 'Content-Type: application/json' \
    -d '{"dataset":"<dataset_id>","symbol":"SYN_BANK_A","aum_levels":[100000,1000000,10000000]}'
  ```
