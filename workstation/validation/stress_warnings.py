"""Transaction-cost & delay stress tests, regime/calendar breakdowns & anti-overfitting warning generator."""
from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any

import numpy as np
import pandas as pd

from .statistics import non_annualized_sharpe


def run_cost_and_delay_stress(
    evaluate_exec_fn: Callable[[float, int], dict[str, Any]],
    *,
    cost_multipliers: tuple[float, ...] = (1.0, 1.5, 2.0, 3.0),
    delay_bars_list: tuple[int, ...] = (0, 1, 2, 3),
) -> dict[str, Any]:
    """Re-run actual simulation across cost scaling multipliers (1x..3x) and execution delays (0..3 bars)."""
    cost_rows: list[dict[str, Any]] = []
    for cm in cost_multipliers:
        r = evaluate_exec_fn(float(cm), 0)
        eq = np.asarray([float(x["equity"]) for x in r["ledger"]], dtype=float)
        rets = np.diff(eq) / eq[:-1] if len(eq) >= 2 else np.array([0.0])
        sr, _, _, _ = non_annualized_sharpe(rets)
        cost_rows.append({
            "cost_multiplier": float(cm),
            "delay_bars": 0,
            "total_return": round(float(r["metrics"]["total_return"]), 6),
            "total_cost": round(float(r["metrics"].get("total_cost", 0.0)), 2),
            "sharpe_annual": round((sr * math.sqrt(252.0)), 4) if sr is not None else None,
            "max_drawdown": round(float(r["metrics"]["max_drawdown"]), 6),
        })

    delay_rows: list[dict[str, Any]] = []
    for d in delay_bars_list:
        r = evaluate_exec_fn(1.0, int(d))
        eq = np.asarray([float(x["equity"]) for x in r["ledger"]], dtype=float)
        rets = np.diff(eq) / eq[:-1] if len(eq) >= 2 else np.array([0.0])
        sr, _, _, _ = non_annualized_sharpe(rets)
        delay_rows.append({
            "cost_multiplier": 1.0,
            "delay_bars": int(d),
            "total_return": round(float(r["metrics"]["total_return"]), 6),
            "sharpe_annual": round((sr * math.sqrt(252.0)), 4) if sr is not None else None,
            "max_drawdown": round(float(r["metrics"]["max_drawdown"]), 6),
        })

    return {"cost_stress": cost_rows, "delay_stress": delay_rows}


def break_down_regimes(
    ledger: list[dict[str, Any]],
    *,
    market_returns: list[float] | None = None,
    vix_series: list[float] | None = None,
) -> dict[str, Any]:
    """Break strategy performance down by vol regime, trend/range, bull/bear, year, VIX & worst-5 periods."""
    if len(ledger) < 5:
        return {"year_by_year": [], "regime_buckets": {}, "worst_5_bars": []}
    df = pd.DataFrame({
        "timestamp": pd.to_datetime([r["timestamp"] for r in ledger]),
        "equity": [float(r["equity"]) for r in ledger],
        "drawdown": [float(r.get("drawdown", 0.0)) for r in ledger],
    })
    df["ret"] = df["equity"].pct_change(fill_method=None).fillna(0.0)
    df["year"] = df["timestamp"].dt.year

    # Year by year
    yearly: list[dict[str, Any]] = []
    for yr, grp in df.groupby("year"):
        r_yr = grp["ret"].to_numpy(dtype=float)
        sr, _, _, _ = non_annualized_sharpe(r_yr)
        yearly.append({
            "year": int(yr),
            "bars": len(grp),
            "total_return": round(float(np.prod(1.0 + r_yr) - 1.0), 6),
            "sharpe_annual": round((sr * math.sqrt(252.0)), 4) if sr is not None else None,
            "max_drawdown": round(float(grp["drawdown"].max()), 6),
        })

    # Regime classification using rolling 15-bar volatility & bull/bear proxy
    m_ret = pd.Series(market_returns[: len(df)] if market_returns and len(market_returns) >= len(df) else df["ret"].values)
    roll_vol = m_ret.rolling(15, min_periods=5).std(ddof=1).fillna(m_ret.std(ddof=1))
    vol_hi = float(roll_vol.quantile(0.67))
    vol_lo = float(roll_vol.quantile(0.33))
    roll_trend = m_ret.rolling(20, min_periods=5).mean().fillna(0.0)

    buckets: dict[str, list[float]] = {
        "LOW_VOL": [],
        "MID_VOL": [],
        "HIGH_VOL": [],
        "BULL_TREND": [],
        "BEAR_OR_DOWN": [],
    }
    for i in range(len(df)):
        rv = float(df["ret"].iloc[i])
        v = float(roll_vol.iloc[i])
        if v <= vol_lo:
            buckets["LOW_VOL"].append(rv)
        elif v >= vol_hi:
            buckets["HIGH_VOL"].append(rv)
        else:
            buckets["MID_VOL"].append(rv)
        if float(roll_trend.iloc[i]) >= 0.0:
            buckets["BULL_TREND"].append(rv)
        else:
            buckets["BEAR_OR_DOWN"].append(rv)

    if vix_series and len(vix_series) >= len(df):
        vx = np.asarray(vix_series[: len(df)], dtype=float)
        vix_med = float(np.nanmedian(vx))
        buckets["VIX_BELOW_MEDIAN"] = [float(df["ret"].iloc[i]) for i in range(len(df)) if vx[i] <= vix_med]
        buckets["VIX_ABOVE_MEDIAN"] = [float(df["ret"].iloc[i]) for i in range(len(df)) if vx[i] > vix_med]

    bucket_summary = {}
    for b_name, r_list in buckets.items():
        if len(r_list) < 2:
            continue
        arr = np.asarray(r_list, dtype=float)
        sr_b, _, _, _ = non_annualized_sharpe(arr)
        bucket_summary[b_name] = {
            "bars": len(arr),
            "cum_return": round(float(np.prod(1.0 + arr) - 1.0), 6),
            "sharpe_annual": round((sr_b * math.sqrt(252.0)), 4) if sr_b is not None else None,
        }

    # Worst 5 bars / periods
    worst_df = df.nsmallest(5, "ret")
    worst_5 = [
        {
            "timestamp": str(row["timestamp"]),
            "return": round(float(row["ret"]), 6),
            "drawdown": round(float(row["drawdown"]), 6),
        }
        for _, row in worst_df.iterrows()
    ]
    return {"year_by_year": yearly, "regime_buckets": bucket_summary, "worst_5_bars": worst_5}


def generate_validation_warnings(
    *,
    n_trials: int,
    trade_count: int,
    dsr: float | None,
    pbo: float | None,
    cost_stress_2x_return: float | None = None,
    delay_1_return: float | None = None,
    holdout_unlock_count: int = 0,
    synthetic: bool = False,
    cost_mode: str = "ILLUSTRATIVE",
    calendar_state: str = "UNVERIFIED",
    regime_buckets: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    """Skepticism-first prominent validation warnings for UI & IC governance gates."""
    warnings: list[dict[str, str]] = []
    if synthetic:
        warnings.append({"code": "SYNTHETIC_DATASET", "severity": "HIGH", "message": "Executed on SYNTHETIC data only; cannot prove real-market alpha."})
    if cost_mode != "VERIFIED_HISTORICAL":
        warnings.append({"code": "ILLUSTRATIVE_COSTS", "severity": "MEDIUM", "message": f"Cost mode is {cost_mode}; net returns are illustrative estimates."})
    if calendar_state != "VERIFIED":
        warnings.append({"code": "UNVERIFIED_CALENDAR", "severity": "HIGH", "message": f"Dataset trading calendar state is {calendar_state}; survivorship/session checks incomplete."})
    if holdout_unlock_count > 0:
        warnings.append({"code": "HOLDOUT_CONTAMINATION", "severity": "CRITICAL", "message": f"Final holdout has been unlocked {holdout_unlock_count} time(s); out-of-sample independence compromised."})
    if n_trials >= 20:
        warnings.append({"code": "DATA_SNOOPING_TRIALS", "severity": "HIGH", "message": f"{n_trials} cumulative global trials increase multiple-testing false discovery risk."})
    if dsr is not None and dsr < 0.80:
        warnings.append({"code": "LOW_DEFLATED_SHARPE", "severity": "HIGH", "message": f"Deflated Sharpe Ratio ({dsr:.2f}) is below 0.80 institutional threshold after accounting for trials."})
    if pbo is not None and pbo >= 0.40:
        warnings.append({"code": "HIGH_PBO_OVERFITTING", "severity": "CRITICAL", "message": f"Probability of Backtest Overfitting ({pbo:.2%}) >= 40%; in-sample winners frequently fail OOS."})
    if trade_count < 30:
        warnings.append({"code": "TOO_FEW_TRADES", "severity": "MEDIUM", "message": f"Only {trade_count} trades observed (< 30 minimum statistical sample)."})
    if cost_stress_2x_return is not None and cost_stress_2x_return <= 0.0:
        warnings.append({"code": "COST_FRAGILITY", "severity": "HIGH", "message": f"Strategy return becomes non-positive ({cost_stress_2x_return:.2%}) under 2x transaction cost stress."})
    if delay_1_return is not None and delay_1_return <= 0.0:
        warnings.append({"code": "DELAY_FRAGILITY", "severity": "MEDIUM", "message": f"Strategy loses edge ({delay_1_return:.2%}) when fills delay by 1 bar."})
    if regime_buckets:
        bull_r = (regime_buckets.get("BULL_TREND") or {}).get("cum_return", 0.0)
        bear_r = (regime_buckets.get("BEAR_OR_DOWN") or {}).get("cum_return", 0.0)
        if bull_r > 0.05 and bear_r < -0.05:
            warnings.append({"code": "REGIME_DEPENDENCE", "severity": "MEDIUM", "message": f"Performance concentrated in bull regime ({bull_r:.2%}) with drawdown in down regimes ({bear_r:.2%})."})
    return warnings
