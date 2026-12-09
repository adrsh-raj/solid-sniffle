---
type: project
name: project-overview
description: QuantDesk (solid-sniffle) scope, repo layout, credentials, and research-only mandate
created: 2026-12-09
updated: 2026-12-09
---

QuantDesk (`https://github.com/adrsh-raj/solid-sniffle`) is an Indian multi-asset quantitative research platform and local backtesting workstation under active development.
- Research mandate (`configs/mandate.toml`): Upstox provider, `point-in-time Nifty 200` daily equities, weekly rebalance, long-only, `mode = "research"`, `live_capital_inr = 0`, `leverage = false`. No live-order broker adapter exists.
- Core Python package (`src/quantdesk/`): stdlib-only research pipeline (`alpha.py`, `research.py`, `riskgate.py`, `execution.py`, `governance.py`, `demo.py`, `pods.py`, `pod_*.py`, `market_replay.py`, `data/`), plus `results.py` terminal/HTTP viewer.
- Local workstation (`workstation/`): FastAPI (`0.115.12`) + DuckDB (`1.3.2`) + PyArrow (`20.0.0`) + Pandas (`2.2.3`) backend and React (`18.3.1`) + TypeScript (`5.8.3`) + Vite (`6.4.1`) + Tailwind + Zustand + TanStack Table/Virtual + ECharts frontend.
- Ignored local/secret paths (`.gitignore`): `.venv/`, `__pycache__/`, `.env`, `.env.*`, `private-data/`, `*.sqlite*`. Upstox tokens must stay out of Git: either `UPSTOX_ACCESS_TOKEN` env var or owner-only (`0600`) file at `~/.config/quantdesk/upstox-token` (enforced by `src/quantdesk/data/credentials.py`).

**Why:** Two distinct surfaces (`src/quantdesk` stdlib core vs `workstation/` venv+npm app) coexist, and strict credential/research-only boundaries protect against accidental secret leaks or live-trading assumptions.
**How to apply:** Check whether a change belongs to `src/quantdesk/` (keep stdlib-clean unless specifically in `pods`/`requirements-pods.txt`) or `workstation/` before adding dependencies or modifying files. Never commit `private-data/`, SQLite caches, or tokens.
**Related:** [[architecture-and-boundaries]], [[tooling-and-environment]]
