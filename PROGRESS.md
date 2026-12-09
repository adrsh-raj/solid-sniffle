# Institutional QuantDesk Progress

## Session Scope & Control
```text
SESSION_SCOPE = P1_P2_VERIFICATION_AND_P3_TO_P10
CONTINUOUS_EXECUTION = TRUE
STOP_AFTER_PHASE = FALSE
REQUIRE_INTERMEDIATE_APPROVAL = FALSE
RESEARCH_AND_PAPER_ONLY = TRUE
```
- Workspace: `/home/kali/Videos/solid-sniffle`
- Development branch: `feat/quantdesk-institutional` (do not merge into `main` without explicit authorization).
- Remote `origin`: `https://github.com/adrsh-raj/solid-sniffle.git`
- Dependencies resolved in `workstation/.venv` (Python 3.11.9): `statsmodels==0.15.0`, `scikit-learn==1.9.1`, `cvxpy==1.9.4` (solvers `CLARABEL`, `SCS`, `SCIPY`, `HIGHS`, `OSQP`), `hmmlearn==0.3.3`, `arch==9.0.0`, `polars==2.2.0`, `scipy==1.17.1`, `duckdb==1.3.2`, `pyarrow==20.0.0`, `hypothesis==6.170.35`, `joblib==1.6.0`, `reportlab==5.1.3`, `playwright==1.65.3` (`google-chrome` headless verified).

## Phase Status

| Phase | Status | Notes / Evidence |
|---|---|---|
| P1 Foundation + Remediation | VERIFIED | Schemas, DuckDB migrations `001..003`, raw receipts, Parquet partitioning, duplicate conflicts, PIT joins/membership, multi-year NSE calendar registry (`VERIFIED`/`PARTIAL`/`UNVERIFIED`/`OUTSIDE_COVERAGE`) + CSV/JSON/NSE import + acceptance blocking, 19-sector taxonomy, linkage graph, scope resolution, central `dataset_capabilities` registry, deterministic synthetic generator, job queue & trial registry, Kite `Retry-After`, Upstox chunking + 401 fail-fast + ISIN master. Evidence: `docs/evidence/P02/remediation.txt` |
| P2 Engine + Remediation | VERIFIED | Shared Decimal/paise kernel (`kernel.py`), 3 explicit India cost modes (`VERIFIED_HISTORICAL`/`USER_CONFIGURED`/`ILLUSTRATIVE`) + options schedules + retroactive effective-date guard + broker vs statutory separation + overnight short borrow + live Upstox calibration, full event/vector parity + lookahead detector + negative control, short-leg policies, capacity curves, hand-checked metrics, Hypothesis invariants. Evidence: `docs/evidence/P02/remediation.txt` |
| P3 Signal Lab | VERIFIED | `workstation/research_lab/` (`signals.py`, `diagnostics.py`, `combine.py`, `runner.py`): causal next-open forward returns, SignalFrame NaN preservation, winsorise/z/rank/sector-neutralise pipeline, cross-sectional IC/ICIR/HAC/decay/quantiles/turnover/breakeven bps + fundamental law check, dedicated single-asset time-series diagnostics, train-only orthogonalisation, 7 chronological walk-forward combiners (equal, IC, ICIR, shrinkage, PCA, ridge, GBM), `/api/research/*` routes + Signal Lab UI readout (`5/5` P3 pytest, `38/38` workstation unittest, `11/11` core, `ruff` clean, `vite build` OK). Evidence: `docs/evidence/P03/tests.txt` |
| P4 S1–S20 | VERIFIED | All 20 original strategies (`S01`–`S20`) in `workstation/signals/`, dependency-ordered (`S09`->`S07`/`S08`->`S06`->rest->`S20`), `STRATEGY_REGISTRY`, `docs/strategies/S01..S20.md`, `/api/strategies` + `/api/runs` integration, prefix invariance, Section 20.1 short-leg policy, strict `NEEDS DATA` gating, planted & multi-seed null checks (`5/5` P4 pytest, `43/43` workstation unittest, `11/11` core unittest, `ruff` clean). Evidence: `docs/evidence/P04/tests.txt` |
| P5 Portfolio and Risk | VERIFIED | `workstation/portfolio/` (`optimizers.py`: 7 genuine optimisers + post-lot rounding + CVXPY dual shadow prices + safe cash-hold fallback, `factor_model.py`: causal `Sigma = B F B^T + D` w/ Euler reconciliation & disabled-factor disclosure, `attribution.py`: factor/Brinson/cost reconciliation) & `workstation/risk/` (`engine.py`: independent short-gate + drawdown hysteresis + loss limits + sizing + layer ablation, `tail.py`: Historical/CF/EVT, `stress.py`: 6 historical + 6 hypothetical) + `/api/portfolio/*` & `/api/risk/*` (`4/4` P5 pytest, `47/47` workstation unittest, `11/11` core unittest, `ruff` clean). Evidence: `docs/evidence/P05/tests.txt` |
| P6 Validation | VERIFIED | `workstation/validation/` (`statistics.py`: exact Bailey-Lopez de Prado PSR/DSR/MinTRL & CSCV PBO; `cv.py`: purged+embargoed K-Fold/CPCV, rolling/anchored walk-forward, 2D stability heatmap logging every search trial to global `trial_registry`; `monte_carlo.py`: stationary block bootstrap + trade reshuffle + matched random entry + shuffle/shift/sector placebos; `stress_warnings.py`: cost 1x–3x & delay 0–3 stress + regime/yearly/worst-5 breakdowns + skepticism warnings; `holdout.py`: DuckDB locked holdout + audited unlock counter) + `/api/validation/*` (`4/4` P6 pytest, `51/51` workstation unittest, `11/11` core unittest, `ruff` clean). Evidence: `docs/evidence/P06/tests.txt` |
| P7 Comparison | VERIFIED | `workstation/comparison/` (`compare.py`: multi-run rebased equity/DD/rolling metrics/corr/highlights/diffs/marginal contribution + incompatibility disclosure policies `strict_fail`/`common_dates`/`union_sparse_disclosure`; `combine.py`: shared-capital netted exposure + `equal`/`custom`/`risk_parity`/`grid`/`random`/`bayesian` explorer + Pareto frontier + global trial registration + DSR overfitting warnings; `workspaces.py`: DuckDB workspace CRUD) + `/api/comparison/*` & `/api/workspaces/*` (`2/2` P7 pytest, `53/53` workstation unittest, `11/11` core unittest, `ruff` clean). Evidence: `docs/evidence/P07/tests.txt` |
| P8 Investment Committee | IN PROGRESS | Implementing `workstation/ic/` (hash-locked pre-registration + deviation logging, strategy dossier, editable scorecard w/ hard integrity gates & 0-score missing evidence, PAPER-ONLY promotion stages, independent forward incubation tracker, kill criteria/post-mortem, model risk register, research journal, IC meeting ranking + HTML & ReportLab PDF memo export) |
| P9 Terminal | NOT_DONE | Next after P8 |
| P10 Hardening | NOT_DONE | Next after P9 |
