---
type: user
name: tooling-and-environment
description: Python 3.11 venv/test commands, frontend build flags, and Gravitas Core/Native runtime status
created: 2026-12-09
updated: 2026-12-09
---

Verified local commands and runtime tooling for `solid-sniffle` (`/home/kali/Videos/solid-sniffle`):
- System Python is 3.14.7; `Makefile` uses `PYTHON ?= python3.11` and `VENV := workstation/.venv`.
- Core test suite (stdlib `unittest`): `PYTHONPATH=src python3 -m unittest discover -s tests -v` (11 tests).
- Workstation test suite: `workstation/.venv/bin/python -m unittest discover -s workstation/tests -v` or `make workstation-test` (all workstation tests), plus `workstation/.venv/bin/python -m pytest workstation/tests/test_p1_foundation.py workstation/tests/test_p2_engine.py -v`.
- Linter in `.venv`: `workstation/.venv/bin/ruff check workstation/schemas.py workstation/data.py workstation/history.py workstation/jobs.py workstation/api.py workstation/data_layer workstation/engine workstation/tests/test_p1_foundation.py workstation/tests/test_p2_engine.py`.
- Workstation dev server: `make workstation` (serves bundled UI + FastAPI at `http://127.0.0.1:8767`).
- Frontend build (`workstation/frontend`): `npm ci --include=dev --bin-links=true --no-audit --no-fund && npm run build` (`tsc --noEmit && vite build`). Keep `--include=dev --bin-links=true` so TypeScript/Vite devDependencies and `.bin` links work even under global `NODE_ENV=production` or npm production config (see commit `28d20d0`).
- Note: `mypy` is not installed globally on PATH; `pytest` and `ruff` live inside `workstation/.venv/bin/` (`polars` 2.2.0 and `scipy` 1.17.1 are installed in `workstation/.venv`).
- Note: `.agents/skills/gravitas/scripts/detect_project.py` reports `"language": "unknown"` and `"validators": []` at repo root because Python/Node manifests live in `requirements-pods.txt`, `workstation/requirements.txt`, and `workstation/frontend/package.json` rather than root `pyproject.toml`/`package.json`—always specify the `unittest` / `Makefile` commands explicitly in task contracts.
- Gravitas status: Core skill is installed at `.agents/skills/gravitas/` (`doctor.py` passes Core check). `agy` CLI is not installed on PATH (Antigravity Desktop 2.0 `hub-2.25.0` is used), so `gravitas-native` hooks are not active via `agy`; the built bundle lives at `/home/kali/Gravitas/dist/gravitas-antigravity`.

**Why:** Prevents using wrong Python environments, omitting `--include=dev --bin-links=true` on npm ci, or assuming native Gravitas hooks are enforcing when only Core is active.
**How to apply:** Use the verified `unittest` and `Makefile` commands above when testing or building changes, and re-run `.agents/skills/gravitas/scripts/doctor.py` if `agy` CLI is later installed.
**Related:** [[project-overview]], [[data-and-acceptance-gates]]
