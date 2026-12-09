"""Institutional Quantitative Strategy Library (S01–S20)."""
from .base import StrategyPlugin
from .registry import STRATEGY_REGISTRY, get_strategy_plugin, list_strategies

__all__ = [
    "STRATEGY_REGISTRY",
    "StrategyPlugin",
    "get_strategy_plugin",
    "list_strategies",
]
