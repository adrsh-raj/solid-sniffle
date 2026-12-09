"""Statistical anti-overfitting validation suite: PSR, DSR, MinTRL, PBO, WF, Purged CV/CPCV, Holdout, Monte Carlo & Stress."""
from .cv import (
    combinatorial_purged_cv,
    parameter_stability_scan,
    purged_kfold_splits,
    walk_forward_validation,
)
from .holdout import (
    ensure_holdout_registered,
    get_holdout_status,
    slice_excluding_holdout,
    unlock_holdout,
)
from .monte_carlo import (
    run_monte_carlo,
    run_placebo_tests,
)
from .statistics import (
    deflated_sharpe_ratio,
    effective_independent_trials,
    minimum_track_record_length,
    non_annualized_sharpe,
    probabilistic_sharpe_ratio,
    probability_of_backtest_overfitting,
)
from .stress_warnings import (
    break_down_regimes,
    generate_validation_warnings,
    run_cost_and_delay_stress,
)

__all__ = [
    "break_down_regimes",
    "combinatorial_purged_cv",
    "deflated_sharpe_ratio",
    "effective_independent_trials",
    "ensure_holdout_registered",
    "generate_validation_warnings",
    "get_holdout_status",
    "minimum_track_record_length",
    "non_annualized_sharpe",
    "parameter_stability_scan",
    "probabilistic_sharpe_ratio",
    "probability_of_backtest_overfitting",
    "purged_kfold_splits",
    "run_cost_and_delay_stress",
    "run_monte_carlo",
    "run_placebo_tests",
    "slice_excluding_holdout",
    "unlock_holdout",
    "walk_forward_validation",
]
