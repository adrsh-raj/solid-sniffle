"""Canonical Registry of Institutional Quantitative Strategies (S01–S20)."""
from __future__ import annotations

from typing import Any

import pandas as pd

from ..schemas import ShortLegPolicy
from .base import StrategyPlugin
from .s01_srsr import S01SectorRelativeStrength
from .s02_illc import S02IndustryLeadLag
from .s03_snrr import S03SectorNeutralResidualReversion
from .s04_iipe import S04IntraIndustryPairs
from .s05_gcc import S05GroupClusterContagion
from .s06_srvs import S06SectorRelativeValue
from .s07_dcre import S07DispersionCorrelationEngine
from .s08_btpo import S08BreadthThrustOverlay
from .s09_vrs import S09VolatilityRegimeSwitcher
from .s10_ogbm import S10OpeningGapModel
from .s11_lsr import S11LiquidityShockReversal
from .s12_ovid import S12OvernightIntradayDecomp
from .s13_msvt import S13MultiSpeedTrend
from .s14_fobc import S14FuturesOIBuildup
from .s15_eece import S15ExpiryEventCalendar
from .s16_rd import S16ResultsDrift
from .s17_mst import S17MacroSensitivityTilt
from .s18_fcim import S18FlowConditionedIndex
from .s19_tqml import S19TechnicalQualityMomentumLowVol
from .s20_msa import S20MetaStrategyAllocator

# Ordered in dependency resolution order (Section 16 / 25):
# S09 first -> S07, S08 -> S06 (consumes S09) -> S01..S05, S10..S19 -> S20 last.
_STRATEGY_CLASSES: tuple[type[StrategyPlugin], ...] = (
    S09VolatilityRegimeSwitcher,
    S07DispersionCorrelationEngine,
    S08BreadthThrustOverlay,
    S06SectorRelativeValue,
    S01SectorRelativeStrength,
    S02IndustryLeadLag,
    S03SectorNeutralResidualReversion,
    S04IntraIndustryPairs,
    S05GroupClusterContagion,
    S10OpeningGapModel,
    S11LiquidityShockReversal,
    S12OvernightIntradayDecomp,
    S13MultiSpeedTrend,
    S14FuturesOIBuildup,
    S15ExpiryEventCalendar,
    S16ResultsDrift,
    S17MacroSensitivityTilt,
    S18FlowConditionedIndex,
    S19TechnicalQualityMomentumLowVol,
    S20MetaStrategyAllocator,
)

STRATEGY_REGISTRY: dict[str, type[StrategyPlugin]] = {
    cls.strategy_id: cls for cls in _STRATEGY_CLASSES
}


def get_strategy_plugin(strategy_id: str) -> StrategyPlugin:
    sid = strategy_id.strip().upper()
    if sid not in STRATEGY_REGISTRY:
        raise ValueError(f"Unknown institutional strategy ID: {strategy_id!r}")
    return STRATEGY_REGISTRY[sid]()


def list_strategies(
    bars: pd.DataFrame | None = None,
    optional_data: dict[str, Any] | None = None,
    *,
    position_mode: ShortLegPolicy = "LONG_ONLY",
) -> list[dict[str, Any]]:
    """Return metadata for all S01–S20 plugins, separating software status vs data availability."""
    rows: list[dict[str, Any]] = []
    for sid in sorted(STRATEGY_REGISTRY):
        plug = STRATEGY_REGISTRY[sid]()
        meta = plug.metadata()
        if bars is not None and not bars.empty:
            avail = plug.check_data_availability(bars, optional_data, position_mode=position_mode)
            meta["data_status"] = avail["data_status"]
            meta["readiness_state"] = avail.get("readiness_state", "READY" if avail["available"] else "NEEDS_OPTIONAL_DATA")
            meta["status_reason"] = avail.get("status_reason", avail["data_status"])
            meta["available"] = avail["available"]
            meta["missing_datasets"] = avail["missing_datasets"]
            meta["required_history_bars"] = avail.get("required_history_bars", plug.warmup_bars)
            meta["minimum_symbols"] = avail.get("minimum_symbols", 1)
            meta["observed_max_bars"] = avail.get("observed_max_bars", 0)
            meta["observed_instruments"] = avail.get("observed_instruments", 0)
            meta["usable_instruments"] = avail.get("usable_instruments", 0)
            meta["recommended_scopes"] = avail.get("recommended_scopes", [])
        else:
            missing_req = [
                r
                for r in plug.required_datasets
                if r not in ("ohlcv", "multi_symbol", "universe_constituents")
                and not (optional_data or {}).get(r)
            ]
            meta["data_status"] = (
                f"NEEDS DATA: {', '.join(missing_req)}" if missing_req else "NEEDS_BARS_SELECTION"
            )
            meta["readiness_state"] = "NEEDS_OPTIONAL_DATA" if missing_req else "INSUFFICIENT_HISTORY"
            meta["status_reason"] = meta["data_status"]
            meta["available"] = not bool(missing_req)
            meta["missing_datasets"] = missing_req
            meta["required_history_bars"] = plug.warmup_bars
            meta["minimum_symbols"] = 4 if "universe_constituents" in plug.required_datasets else (2 if "multi_symbol" in plug.required_datasets else 1)
            meta["observed_max_bars"] = 0
            meta["observed_instruments"] = 0
            meta["usable_instruments"] = 0
            meta["recommended_scopes"] = ["NIFTY_200"]
        rows.append(meta)
    return rows
