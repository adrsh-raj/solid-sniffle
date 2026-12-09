"""Historical market stress replays and hypothetical portfolio shock tests."""
from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd

HISTORICAL_STRESS_EPISODES = (
    ("2008_GFC", "2008-09-01", "2008-11-30", "Global Financial Crisis selloff"),
    ("2013_TAPER_TANTRUM", "2013-07-15", "2013-09-05", "INR / Taper Tantrum rates shock"),
    ("2016_DEMONETISATION", "2016-11-08", "2016-12-09", "Demonetisation domestic liquidity shock"),
    ("2020_COVID_CRASH", "2020-02-20", "2020-03-31", "March 2020 pandemic circuit-breaker selloff"),
    ("2022_RATE_HIKE_YEAR", "2022-01-03", "2022-06-20", "Global monetary tightening drawdown"),
    ("2024_ELECTION_DAY", "2024-06-03", "2024-06-05", "June 2024 Indian election result single-day shock"),
)


def evaluate_stress_scenarios(
    *,
    weights: dict[str, float],
    capital: float = 100000.0,
    sector_map: dict[str, str] | None = None,
    betas: dict[str, float] | None = None,
    adv_inr: dict[str, float] | None = None,
    cov_matrix: np.ndarray | None = None,
    symbols: list[str] | None = None,
    bars: pd.DataFrame | None = None,
    limits: dict[str, float] | None = None,
    usdinr_betas: dict[str, float] | None = None,
    worst_sector_override: str | None = None,
) -> dict[str, Any]:
    """Evaluate hypothetical shocks + exact available/missing status for historical India stress windows."""
    syms = symbols or sorted(weights.keys())
    w = {s: float(weights.get(s, 0.0)) for s in syms}
    sec_map = {s: (sector_map or {}).get(s, "Unclassified") for s in syms}
    beta_map = {s: float((betas or {}).get(s, 1.0)) for s in syms}
    lim = limits or {"max_stress_loss_pct": 0.12, "max_liq_days": 5.0, "annual_vol_cap": 0.35}

    # 1. Historical replays based ONLY on dates present in bars (never invented!)
    hist_results: list[dict[str, Any]] = []
    if bars is not None and not bars.empty and "timestamp" in bars.columns:
        df = bars.copy()
        df["timestamp"] = pd.to_datetime(df["timestamp"])
        piv = df.pivot_table(index="timestamp", columns="symbol", values="close").sort_index()
        rets = piv.pct_change(fill_method=None)
        idx_dates = piv.index.tz_localize(None) if piv.index.tz is not None else piv.index
        for ep_id, start_s, end_s, desc in HISTORICAL_STRESS_EPISODES:
            mask = (idx_dates >= pd.Timestamp(start_s)) & (idx_dates <= pd.Timestamp(end_s))
            sub_r = rets.iloc[mask]
            if len(sub_r) < 1:
                hist_results.append({
                    "episode_id": ep_id,
                    "window": f"{start_s}..{end_s}",
                    "description": desc,
                    "status": "HISTORICAL_DATES_MISSING_FROM_DATASET",
                    "portfolio_return": None,
                    "portfolio_pnl_inr": None,
                    "limit_breaches": [],
                })
                continue
            p_daily = pd.Series(0.0, index=sub_r.index)
            for s in syms:
                if s in sub_r.columns:
                    p_daily += sub_r[s].fillna(0.0) * w[s]
            cum_ret = float((1.0 + p_daily).prod() - 1.0)
            breaches = ["max_stress_loss_pct"] if -cum_ret > lim.get("max_stress_loss_pct", 0.12) else []
            hist_results.append({
                "episode_id": ep_id,
                "window": f"{start_s}..{end_s}",
                "description": desc,
                "status": "AVAILABLE_IN_DATASET",
                "bars_covered": len(sub_r),
                "portfolio_return": round(cum_ret, 6),
                "portfolio_pnl_inr": round(cum_ret * capital, 2),
                "limit_breaches": breaches,
            })
    else:
        for ep_id, start_s, end_s, desc in HISTORICAL_STRESS_EPISODES:
            hist_results.append({
                "episode_id": ep_id,
                "window": f"{start_s}..{end_s}",
                "description": desc,
                "status": "HISTORICAL_DATES_MISSING_FROM_DATASET",
                "portfolio_return": None,
                "portfolio_pnl_inr": None,
                "limit_breaches": [],
            })

    # 2. Hypothetical deterministic shocks
    hypo: list[dict[str, Any]] = []
    max_loss_lim = lim.get("max_stress_loss_pct", 0.12)

    # A) Index -10%
    idx_ret = sum(w[s] * beta_map[s] * (-0.10) for s in syms)
    hypo.append({
        "scenario_id": "INDEX_MINUS_10",
        "description": "Broad market index drops -10% (beta-weighted)",
        "portfolio_return": round(idx_ret, 6),
        "portfolio_pnl_inr": round(idx_ret * capital, 2),
        "limit_breaches": ["max_stress_loss_pct"] if -idx_ret > max_loss_lim else [],
    })

    # B) Sector -20% (largest exposed sector unless overridden)
    sec_exp: dict[str, float] = {}
    for s in syms:
        sec_exp[sec_map[s]] = sec_exp.get(sec_map[s], 0.0) + w[s]
    worst_sec = worst_sector_override or (max(sec_exp, key=lambda k: abs(sec_exp[k])) if sec_exp else "Unclassified")
    sec_ret = -0.20 * sec_exp.get(worst_sec, 0.0)
    hypo.append({
        "scenario_id": "SECTOR_MINUS_20",
        "description": f"Heaviest exposed sector ({worst_sec}) drops -20%",
        "affected_sector": worst_sec,
        "portfolio_return": round(sec_ret, 6),
        "portfolio_pnl_inr": round(sec_ret * capital, 2),
        "limit_breaches": ["max_stress_loss_pct"] if -sec_ret > max_loss_lim else [],
    })

    # C) USDINR +5% shock (positive IT/Pharma export tilt or explicit usdinr_betas)
    fx_ret = 0.0
    for s in syms:
        if usdinr_betas and s in usdinr_betas:
            b_fx = float(usdinr_betas[s])
        else:
            b_fx = 0.45 if sec_map[s] in ("IT", "Pharma") else (-0.25 if sec_map[s] in ("Aviation/Logistics", "Oil & Gas", "Banks") else -0.10)
        fx_ret += w[s] * b_fx * 0.05
    hypo.append({
        "scenario_id": "USDINR_PLUS_5",
        "description": "INR depreciates +5% (USDINR +5%)",
        "portfolio_return": round(fx_ret, 6),
        "portfolio_pnl_inr": round(fx_ret * capital, 2),
        "limit_breaches": ["max_stress_loss_pct"] if -fx_ret > max_loss_lim else [],
    })

    # D) VIX 2x & E) Correlation -> 0.90
    w_vec = np.array([w[s] for s in syms], dtype=float)
    base_vol = 0.16
    stress_corr_vol: float | None = None
    vix_2x_vol = base_vol * 2.0
    if cov_matrix is not None and cov_matrix.shape == (len(syms), len(syms)):
        cov_ann = np.asarray(cov_matrix, dtype=float) * 252.0
        base_var = float(w_vec @ cov_ann @ w_vec)
        base_vol = math.sqrt(max(base_var, 0.0))
        vix_2x_vol = base_vol * 2.0
        sd_vec = np.sqrt(np.maximum(np.diag(cov_ann), 1e-8))
        corr_90 = np.full((len(syms), len(syms)), 0.90)
        np.fill_diagonal(corr_90, 1.0)
        cov_90 = corr_90 * np.outer(sd_vec, sd_vec)
        stress_corr_vol = math.sqrt(max(float(w_vec @ cov_90 @ w_vec), 0.0))

    hypo.append({
        "scenario_id": "VIX_2X",
        "description": "Volatility regime doubles (2x asset vol & VaR impact)",
        "baseline_vol_annual": round(base_vol, 6),
        "stressed_vol_annual": round(vix_2x_vol, 6),
        "portfolio_return": round(-1.645 * (vix_2x_vol / math.sqrt(252.0)), 6),
        "portfolio_pnl_inr": round(-1.645 * (vix_2x_vol / math.sqrt(252.0)) * capital, 2),
        "limit_breaches": ["annual_vol_cap"] if vix_2x_vol > lim.get("annual_vol_cap", 0.35) else [],
    })
    hypo.append({
        "scenario_id": "CORRELATION_0_9",
        "description": "Diversification breakdown: all off-diagonal pairwise correlations jump to 0.90",
        "baseline_vol_annual": round(base_vol, 6),
        "stressed_vol_annual": round(stress_corr_vol if stress_corr_vol is not None else base_vol * 1.6, 6),
        "portfolio_return": round(-1.645 * ((stress_corr_vol or base_vol * 1.6) / math.sqrt(252.0)), 6),
        "portfolio_pnl_inr": round(-1.645 * ((stress_corr_vol or base_vol * 1.6) / math.sqrt(252.0)) * capital, 2),
        "limit_breaches": ["annual_vol_cap"] if (stress_corr_vol or base_vol * 1.6) > lim.get("annual_vol_cap", 0.35) else [],
    })

    # F) Liquidity halves
    liq_days: list[float] = []
    part_rate = 0.10
    for s in syms:
        pos_inr = abs(w[s]) * capital
        adv = float((adv_inr or {}).get(s, capital * 10.0))
        halved_cap = max(adv * 0.5 * part_rate, 1.0)
        if pos_inr > 0:
            liq_days.append(pos_inr / halved_cap)
    max_days = max(liq_days) if liq_days else 0.0
    hypo.append({
        "scenario_id": "LIQUIDITY_HALVES",
        "description": "Market ADV drops 50% at 10% participation ceiling",
        "max_days_to_liquidate": round(max_days, 4),
        "portfolio_return": round(-0.005 * max_days * float(np.sum(np.abs(w_vec))), 6),
        "portfolio_pnl_inr": round(-0.005 * max_days * float(np.sum(np.abs(w_vec))) * capital, 2),
        "limit_breaches": ["max_liq_days"] if max_days > lim.get("max_liq_days", 5.0) else [],
    })

    return {
        "historical_scenarios": hist_results,
        "hypothetical_scenarios": hypo,
    }
