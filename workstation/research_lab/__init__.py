"""QuantDesk Signal Research Laboratory (Phase P3)."""
from .combine import COMBINE_METHODS, combine_signals_walk_forward
from .diagnostics import (
    compute_signal_diagnostics,
    orthogonalise_signal,
)
from .runner import extract_strategy_signal_frame
from .signals import (
    apply_signal_pipeline,
    build_signal_frame,
    compute_forward_returns,
)

__all__ = [
    "COMBINE_METHODS",
    "apply_signal_pipeline",
    "build_signal_frame",
    "combine_signals_walk_forward",
    "compute_forward_returns",
    "compute_signal_diagnostics",
    "extract_strategy_signal_frame",
    "orthogonalise_signal",
]
