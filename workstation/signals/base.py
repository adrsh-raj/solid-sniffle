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
        """Separate software readiness from dataset availability with fine-grained readiness states."""
        opt = optional_data or {}
        missing: list[str] = []
        n_syms = 0
        max_sym_bars = 0
        intraday_flag = False
        has_sector = False

        if bars is None or bars.empty:
            missing.append("ohlcv")
        else:
            n_syms = int(bars["symbol"].nunique())
            sym_counts = bars.groupby("symbol").size()
            max_sym_bars = int(sym_counts.max()) if not sym_counts.empty else 0
            intraday_flag = is_intraday_panel(bars)
            has_sector = ("sector" in bars.columns and bars["sector"].notna().any()) or bool(opt.get("sector_map"))

        for req in self.required_datasets:
            if req == "ohlcv":
                continue
            if req == "open_interest" and (bars is None or "oi" not in bars.columns or not bars["oi"].notna().any() or float(bars["oi"].fillna(0).abs().sum()) <= 0.0):
                fno_val = opt.get("fno_chain")
                has_fno_df = (
                    isinstance(fno_val, pd.DataFrame)
                    and not fno_val.empty
                    and {"symbol", "oi"}.issubset(fno_val.columns)
                    and bars is not None
                    and not bars.empty
                    and bool(set(bars["symbol"].astype(str)).intersection(set(fno_val["symbol"].astype(str))))
                    and int(fno_val.groupby("symbol")["date" if "date" in fno_val.columns else "oi"].nunique().max()) >= int(self.warmup_bars)
                )
                if not has_fno_df and not (isinstance(fno_val, (list, dict)) and bool(fno_val)):
                    missing.append("open_interest")
            elif req == "intraday_bars" and not intraday_flag:
                missing.append("intraday_bars")
            elif req == "multi_symbol" and n_syms < 2:
                missing.append("multi_symbol_universe")
            elif req == "universe_constituents" and n_syms < 4:
                missing.append("universe_constituents")
            elif req not in ("open_interest", "intraday_bars", "multi_symbol", "universe_constituents"):
                val = opt.get(req)
                if val is None or (isinstance(val, pd.DataFrame) and val.empty) or (isinstance(val, (list, dict)) and not val):
                    missing.append(req)

        if position_mode == "INTRADAY" and not intraday_flag:
            missing.append("intraday_bars")
        elif position_mode == "FUTURES" and not opt.get("has_futures_chain") and (
            bars is None or "oi" not in bars.columns or float(bars["oi"].fillna(0).abs().sum()) <= 0.0
        ):
            missing.append("fno_chain")

        missing = list(dict.fromkeys(missing))
        insufficient_hist = bars is not None and not bars.empty and max_sym_bars < int(self.warmup_bars)

        if "ohlcv" in missing:
            readiness_state = "NEEDS_OPTIONAL_DATA"
            reason = f"{self.strategy_id} requires OHLCV bar data."
        elif "intraday_bars" in missing:
            readiness_state = "UNSUPPORTED_TIMEFRAME"
            reason = f"{self.strategy_id} ({position_mode}) requires intraday bars (5m/15m/1h); current dataset is daily or single-bar-per-day."
        elif "multi_symbol_universe" in missing or "universe_constituents" in missing:
            readiness_state = "INSUFFICIENT_INSTRUMENTS"
            req_cnt = 4 if "universe_constituents" in missing else 2
            reason = (
                f"{self.strategy_id} requires >= {req_cnt} symbols (selected scope has {n_syms}). "
                "Switch to Nifty 200, Nifty 50, or a multi-stock Sector/Basket scope."
            )
        elif missing:
            readiness_state = "NEEDS_OPTIONAL_DATA"
            reason = f"{self.strategy_id} missing required auxiliary dataset(s): {', '.join(missing)}."
        elif insufficient_hist:
            readiness_state = "INSUFFICIENT_HISTORY"
            missing.append(f"history>={self.warmup_bars}")
            reason = (
                f"{self.strategy_id} requires >= {self.warmup_bars} bars per symbol for warm-up; "
                f"selected dataset has max {max_sym_bars} bars. Switch timeframe to 1d multi-year or extend start date."
            )
        else:
            readiness_state = "READY"
            reason = f"{self.strategy_id} ready ({n_syms} symbols, max {max_sym_bars} bars, sector_map={'yes' if has_sector else 'fallback'})."

        recommended_scopes = (
            ["INDEX", "NIFTY_200"]
            if self.output_type == "overlay"
            else (["NIFTY_200", "SECTOR:IT", "SECTOR:Banks"] if "multi_symbol" in self.required_datasets else ["SINGLE:INFY", "NIFTY_200", "INDEX"])
        )

        if missing:
            return {
                "data_status": f"NEEDS DATA: {', '.join(missing)}",
                "readiness_state": readiness_state,
                "status_reason": reason,
                "available": False,
                "missing_datasets": missing,
                "required_history_bars": int(self.warmup_bars),
                "observed_max_bars": max_sym_bars,
                "observed_instruments": n_syms,
                "timeframe_detected": "intraday" if intraday_flag else "1d",
                "recommended_scopes": recommended_scopes,
                "variant": "blocked_missing_data",
            }
        return {
            "data_status": "AVAILABLE",
            "readiness_state": "READY",
            "status_reason": reason,
            "available": True,
            "missing_datasets": [],
            "required_history_bars": int(self.warmup_bars),
            "observed_max_bars": max_sym_bars,
            "observed_instruments": n_syms,
            "timeframe_detected": "intraday" if intraday_flag else "1d",
            "recommended_scopes": recommended_scopes,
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
