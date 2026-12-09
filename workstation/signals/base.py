"""Canonical strategy plugin contract for Institutional QuantDesk strategies S01–S20."""
from __future__ import annotations

import json
import math
from typing import Any, ClassVar, Literal

import numpy as np
import pandas as pd
from pydantic import BaseModel

from ..research_lab.signals import build_signal_frame
from ..schemas import ShortLegPolicy

OutputKind = Literal["rank", "target", "overlay", "sleeve"]


def benjamini_hochberg_fdr(p_values: list[float]) -> list[float]:
    """Return Benjamini-Hochberg adjusted p-values (q-values) preserving input ordering."""
    m = len(p_values)
    if m == 0:
        return []
    arr = np.asarray([1.0 if (p is None or not math.isfinite(float(p))) else float(p) for p in p_values], dtype=float)
    order = np.argsort(arr)
    ranked = arr[order] * m / np.arange(1, m + 1, dtype=float)
    # Enforce monotonicity from largest rank backwards
    q_sorted = np.minimum.accumulate(ranked[::-1])[::-1]
    q_sorted = np.clip(q_sorted, 0.0, 1.0)
    out = np.empty(m, dtype=float)
    out[order] = q_sorted
    return [float(x) for x in out]


def clean_optional_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def normalize_ohlcv(bars: pd.DataFrame) -> pd.DataFrame:
    """Validate and sort multi-symbol OHLCV bars in IST without mutating caller frame."""
    req = {"timestamp", "symbol", "open", "high", "low", "close", "volume"}
    missing = req - set(bars.columns)
    if missing:
        raise ValueError(f"Missing required OHLCV columns: {sorted(missing)}")
    df = bars.copy()
    ts = pd.to_datetime(df["timestamp"], errors="raise")
    df["timestamp"] = ts.dt.tz_localize("Asia/Kolkata") if ts.dt.tz is None else ts.dt.tz_convert("Asia/Kolkata")
    df["symbol"] = df["symbol"].astype(str).str.strip()
    if "instrument_id" not in df.columns:
        df["instrument_id"] = df["symbol"]
    if "available_at" not in df.columns:
        df["available_at"] = df["timestamp"]
    else:
        av = pd.to_datetime(df["available_at"], errors="raise")
        df["available_at"] = av.dt.tz_localize("Asia/Kolkata") if av.dt.tz is None else av.dt.tz_convert("Asia/Kolkata")
    return df.sort_values(["timestamp", "symbol"]).reset_index(drop=True)


def extract_sector_map(
    bars: pd.DataFrame,
    optional_data: dict[str, Any] | None = None,
) -> dict[str, str]:
    opt = optional_data or {}
    smap = dict(opt.get("sector_map") or {})
    if "sector" in bars.columns:
        for sym, sec in zip(bars["symbol"].astype(str), bars["sector"].astype(str)):
            if sym not in smap and sec and sec != "nan":
                smap[sym] = sec
    for sym in bars["symbol"].astype(str).unique():
        if sym not in smap:
            if "BANK" in sym.upper():
                smap[sym] = "Banks"
            elif "IT" in sym.upper():
                smap[sym] = "IT"
            elif "AUTO" in sym.upper():
                smap[sym] = "Auto"
            elif "PHARMA" in sym.upper():
                smap[sym] = "Pharma"
            else:
                smap[sym] = "General"
    return smap


def enforce_short_leg_score_policy(
    score: float | None,
    position_mode: ShortLegPolicy,
    *,
    short_leg_policy_applies: bool,
) -> tuple[float | None, str | None]:
    """Under LONG_ONLY on L/S-capable stock strategies, map negative shorts cleanly or block as zero with tag."""
    if score is None or not math.isfinite(score):
        return None, None
    if short_leg_policy_applies and position_mode == "LONG_ONLY" and score < 0.0:
        return 0.0, "long_only_short_leg_suppressed"
    return float(score), None


def is_intraday_panel(bars: pd.DataFrame) -> bool:
    if bars.empty:
        return False
    first_sym = str(bars["symbol"].iloc[0])
    sub = bars[bars["symbol"] == first_sym]
    if len(sub) < 2:
        return False
    dates = pd.to_datetime(sub["timestamp"]).dt.date
    return int(dates.nunique()) < len(sub)


class StrategyPlugin:
    """Base contract satisfied by all institutional QuantDesk strategies S01–S20."""

    strategy_id: ClassVar[str]
    name: ClassVar[str]
    version: ClassVar[str] = "1.0.0"
    params_schema: ClassVar[type[BaseModel]]
    search_space: ClassVar[dict[str, list[Any]]] = {}
    hypothesis: ClassVar[str]
    economic_rationale: ClassVar[str]
    formulas: ClassVar[str]
    required_datasets: ClassVar[tuple[str, ...]] = ("ohlcv",)
    optional_datasets: ClassVar[tuple[str, ...]] = ()
    warmup_bars: ClassVar[int] = 20
    holding_horizon: ClassVar[str] = "5d"
    execution_timing: ClassVar[str] = "Signal at bar close t, execute at next bar open t+1"
    supported_position_modes: ClassVar[tuple[ShortLegPolicy, ...]] = ("LONG_ONLY", "FUTURES")
    output_type: ClassVar[OutputKind] = "rank"
    explainability_fields: ClassVar[tuple[str, ...]] = ("raw_score", "reason_codes")
    failure_conditions: ClassVar[str] = ""
    capacity_notes: ClassVar[str] = ""
    short_leg_policy_applies: ClassVar[bool] = False
    implementation_status: ClassVar[Literal["IMPLEMENTED", "PARTIAL", "NOT_DONE"]] = "IMPLEMENTED"

    def __init__(self) -> None:
        self._fitted_state: dict[str, Any] = {}

    def reset(self) -> None:
        self._fitted_state = {}

    def metadata(self) -> dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "name": self.name,
            "version": self.version,
            "params_schema": self.params_schema.model_json_schema(),
            "search_space": self.search_space,
            "hypothesis": self.hypothesis,
            "economic_rationale": self.economic_rationale,
            "formulas": self.formulas,
            "required_datasets": list(self.required_datasets),
            "optional_datasets": list(self.optional_datasets),
            "warmup_bars": self.warmup_bars,
            "holding_horizon": self.holding_horizon,
            "execution_timing": self.execution_timing,
            "supported_position_modes": list(self.supported_position_modes),
            "output_type": self.output_type,
            "explainability_fields": list(self.explainability_fields),
            "failure_conditions": self.failure_conditions,
            "capacity_notes": self.capacity_notes,
            "short_leg_policy_applies": self.short_leg_policy_applies,
            "implementation_status": self.implementation_status,
        }

    def check_data_availability(
        self,
        bars: pd.DataFrame,
        optional_data: dict[str, Any] | None = None,
        *,
        position_mode: ShortLegPolicy = "LONG_ONLY",
    ) -> dict[str, Any]:
        """Separate software readiness from dataset availability (`AVAILABLE` vs `NEEDS DATA`)."""
        opt = optional_data or {}
        missing: list[str] = []
        if bars is None or bars.empty:
            missing.append("ohlcv")
        for req in self.required_datasets:
            if req == "ohlcv":
                continue
            if req == "open_interest" and (bars is None or "oi" not in bars.columns or not bars["oi"].notna().any()):
                if not opt.get("fno_chain"):
                    missing.append("open_interest")
            elif req == "intraday_bars" and (bars is None or not is_intraday_panel(bars)):
                missing.append("intraday_bars")
            elif req == "multi_symbol" and (bars is None or int(bars["symbol"].nunique()) < 2):
                missing.append("multi_symbol_universe")
            elif req == "universe_constituents" and (bars is None or int(bars["symbol"].nunique()) < 4):
                missing.append("universe_constituents")
            elif req not in ("open_interest", "intraday_bars", "multi_symbol", "universe_constituents"):
                val = opt.get(req)
                if val is None or (isinstance(val, pd.DataFrame) and val.empty) or (isinstance(val, (list, dict)) and not val):
                    missing.append(req)

        if position_mode == "INTRADAY" and not is_intraday_panel(bars):
            missing.append("intraday_bars")
        elif position_mode == "FUTURES" and not opt.get("has_futures_chain") and "oi" not in (bars.columns if bars is not None else []):
            missing.append("fno_chain")

        if missing:
            return {
                "data_status": f"NEEDS DATA: {', '.join(missing)}",
                "available": False,
                "missing_datasets": missing,
                "variant": "blocked_missing_data",
            }
        return {
            "data_status": "AVAILABLE",
            "available": True,
            "missing_datasets": [],
            "variant": position_mode.lower() if self.short_leg_policy_applies else "standard",
        }

    def fit(
        self,
        train_bars: pd.DataFrame,
        params: BaseModel | None = None,
        optional_data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        del train_bars, params, optional_data
        return {}

    def _compute_raw(
        self,
        bars: pd.DataFrame,
        params: BaseModel,
        optional_data: dict[str, Any] | None = None,
        position_mode: ShortLegPolicy = "LONG_ONLY",
    ) -> pd.DataFrame:
        raise NotImplementedError

    def transform(
        self,
        bars: pd.DataFrame,
        params: BaseModel | dict[str, Any] | None = None,
        state: dict[str, Any] | None = None,
        optional_data: dict[str, Any] | None = None,
        position_mode: ShortLegPolicy = "LONG_ONLY",
    ) -> dict[str, Any]:
        del state
        validated = (
            params
            if isinstance(params, self.params_schema)
            else self.params_schema(**(params or {}))
        )
        df = normalize_ohlcv(bars)
        avail = self.check_data_availability(df, optional_data, position_mode=position_mode)
        if not avail["available"]:
            # Return explicitly blocked SignalFrame (scores NaN, eligible False, exact NEEDS DATA reason)
            empty_frame = df[["timestamp", "symbol", "instrument_id", "available_at"]].copy()
            empty_frame["raw_score"] = np.nan
            empty_frame["eligible"] = False
            empty_frame["reason_codes"] = json.dumps([avail["data_status"]])
            sf = build_signal_frame(
                empty_frame,
                strategy_id=self.strategy_id,
                strategy_version=self.version,
                sector_map=extract_sector_map(df, optional_data),
            )
            return {
                "strategy_id": self.strategy_id,
                "name": self.name,
                "version": self.version,
                "implementation_status": self.implementation_status,
                "data_status": avail["data_status"],
                "available": False,
                "position_mode": position_mode,
                "output_type": self.output_type,
                "variant": avail["variant"],
                "signals": sf,
                "diagnostics": {"missing_datasets": avail["missing_datasets"]},
            }

        raw_result, diagnostics = self._compute_raw(
            df, validated, optional_data=optional_data, position_mode=position_mode
        )
        # Apply Section 20.1 short-leg policy if relevant
        raw_result = raw_result.copy()
        extra_reason: list[Any] = raw_result.get("reason_codes", ["ok"] * len(raw_result)).tolist()
        if self.short_leg_policy_applies and position_mode == "LONG_ONLY":
            new_scores = []
            for idx, val in enumerate(raw_result["raw_score"].tolist()):
                if val is not None and pd.notna(val) and float(val) < 0.0:
                    new_scores.append(0.0)
                    r_cur = extra_reason[idx]
                    codes = list(r_cur) if isinstance(r_cur, list) else ([r_cur] if r_cur else [])
                    if "long_only_short_suppressed" not in codes:
                        codes.append("long_only_short_suppressed")
                    extra_reason[idx] = codes
                else:
                    new_scores.append(val)
            raw_result["raw_score"] = new_scores
            raw_result["reason_codes"] = extra_reason

        sf = build_signal_frame(
            raw_result,
            strategy_id=self.strategy_id,
            strategy_version=self.version,
            sector_map=extract_sector_map(df, optional_data),
        )
        diagnostics = {**diagnostics, "variant": avail["variant"], "position_mode": position_mode}
        return {
            "strategy_id": self.strategy_id,
            "name": self.name,
            "version": self.version,
            "implementation_status": self.implementation_status,
            "data_status": avail["data_status"],
            "available": True,
            "position_mode": position_mode,
            "output_type": self.output_type,
            "variant": avail["variant"],
            "signals": sf,
            "diagnostics": diagnostics,
        }
