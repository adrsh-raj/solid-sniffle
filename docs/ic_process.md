# Investment Committee (IC) Governance Process

**Notice:** QuantDesk is strictly a **RESEARCH and PAPER-ONLY** workstation. No live order placement, routing, or broker execution exists anywhere.

## Stage Progression (Sequential & Paper Only)
1. **RESEARCH**: Initial hypothesis registered via SHA-256 hash-locked Pre-Registration (`preregistrations`). Amendments preserve the original hash and log explicit deviation records.
2. **INCUBATION (Paper Only)**: Strategy dossier built linking runs, validation report (DSR, PBO, trial count, warnings), ICIR, and artifact hashes.
3. **PILOT (Paper Only)**: Requires sustained forward-only paper observations (`paper_observations`; historical replay explicitly rejected!).
4. **SCALED (Paper Only)** or **RETIRED**: Kill criteria monitor forward drawdown, tracking drift $z$-score, and IC decay; breaches trigger a mandatory post-mortem workflow appended to the searchable Research Journal.

## Scorecard & Hard Promotion Gates (`workstation/ic/governance.py`)
- Editable 10-criterion weighted scorecard summing to 100 points: Signal Quality (ICIR), OOS Consistency, Deflated Sharpe, Drawdown Behaviour, Cost Robustness, Capacity, Diversification vs Book, Simplicity, Economic Plausibility, and Data Quality.
- **Missing Evidence = 0.0 points**: absent metrics never default to passing scores.
- **Non-Overridable Hard Blocks**: `SYNTHETIC_DATASET`, `ILLUSTRATIVE_OR_UNVERIFIED_COSTS`, `UNVERIFIED_TRADING_CALENDAR`, `HOLDOUT_CONTAMINATION (>1)`, `LOOKAHEAD_OR_LEAKAGE_DETECTED`, `EXCESSIVE_PBO (>0.50)`, and pre-registration deviations block `APPROVE` stage promotion regardless of numeric score.

## Exports & Audit
- **IC Meeting View** (`GET /api/ic/meeting`): ranks dossiers by scorecard total and computes marginal book impact (`delta_sharpe`, `delta_max_drawdown`).
- **Memos** (`GET /api/ic/dossiers/{id}/memo?format=html|pdf`): exports self-contained HTML or ReportLab binary PDF memos with itemized hard blocks, artifact hashes, and reviewer decisions (`Researcher`, `Risk`, `PM`).
