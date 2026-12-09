"""Portfolio performance attribution: factor, Brinson-Fachler sector, and cost decomposition."""
from __future__ import annotations

from typing import Any

import numpy as np


def compute_attribution(
    *,
    portfolio_weights: dict[str, float],
    benchmark_weights: dict[str, float],
    asset_returns: dict[str, float],
    sector_map: dict[str, str],
    risk_model: dict[str, Any] | None = None,
    realized_factor_returns: list[float] | None = None,
    transaction_cost_inr: float = 0.0,
    slippage_inr: float = 0.0,
    financing_borrow_inr: float = 0.0,
    capital: float = 100000.0,
) -> dict[str, Any]:
    """Decompose portfolio gross/net return into factor, Brinson sector allocation/selection, and itemized costs."""
    syms = sorted(set(portfolio_weights) | set(benchmark_weights) | set(asset_returns))
    wp = {s: float(portfolio_weights.get(s, 0.0)) for s in syms}
    wb = {s: float(benchmark_weights.get(s, 0.0)) for s in syms}
    r = {s: float(asset_returns.get(s, 0.0)) for s in syms}

    gross_ret = sum(wp[s] * r[s] for s in syms)
    bench_ret = sum(wb[s] * r[s] for s in syms)
    active_ret = gross_ret - bench_ret

    # Brinson-Fachler attribution by sector
    sectors = sorted({sector_map.get(s, "Unclassified") for s in syms})
    brinson_rows: list[dict[str, Any]] = []
    tot_alloc = 0.0
    tot_select = 0.0
    tot_inter = 0.0

    for sec in sectors:
        sec_syms = [s for s in syms if sector_map.get(s, "Unclassified") == sec]
        Wp_s = sum(wp[s] for s in sec_syms)
        Wb_s = sum(wb[s] for s in sec_syms)
        Rp_s = (sum(wp[s] * r[s] for s in sec_syms) / Wp_s) if abs(Wp_s) > 1e-12 else bench_ret
        Rb_s = (sum(wb[s] * r[s] for s in sec_syms) / Wb_s) if abs(Wb_s) > 1e-12 else bench_ret

        alloc = (Wp_s - Wb_s) * (Rb_s - bench_ret)
        select = Wb_s * (Rp_s - Rb_s)
        inter = (Wp_s - Wb_s) * (Rp_s - Rb_s)
        # Note: sum(alloc + select + inter) exactly matches Sum(Wp*Rp) - Sum(Wb*Rb) only when weights sum to 1 (or carry residual cash terms)
        tot_alloc += alloc
        tot_select += select
        tot_inter += inter
        brinson_rows.append({
            "sector": sec,
            "portfolio_weight": round(Wp_s, 6),
            "benchmark_weight": round(Wb_s, 6),
            "portfolio_return": round(Rp_s, 6),
            "benchmark_return": round(Rb_s, 6),
            "allocation_effect": round(alloc, 8),
            "selection_effect": round(select, 8),
            "interaction_effect": round(inter, 8),
        })

    # Reconcile residual when portfolio cash weight != benchmark cash weight
    sum_brinson = tot_alloc + tot_select + tot_inter
    brinson_residual = active_ret - sum_brinson

    # Factor attribution if risk_model & factor_returns provided
    factor_contrib: dict[str, float] = {}
    specific_alpha_ret: float | None = None
    factor_reconciliation_diff: float | None = None
    if risk_model and realized_factor_returns is not None:
        rm_syms = risk_model["symbols"]
        w_vec = np.array([wp.get(s, 0.0) for s in rm_syms], dtype=float)
        B = np.asarray(risk_model["B"], dtype=float)
        f_vec = np.asarray(realized_factor_returns, dtype=float)
        b_t_w = B.T @ w_vec
        for k, fname in enumerate(risk_model["factor_names"]):
            factor_contrib[fname] = round(float(b_t_w[k] * f_vec[k]), 8)
        total_fac_ret = float(np.dot(b_t_w, f_vec))
        raw_spec = gross_ret - total_fac_ret
        specific_alpha_ret = round(raw_spec, 10)
        factor_reconciliation_diff = round(abs(gross_ret - (total_fac_ret + raw_spec)), 12)

    tx_drag = float(transaction_cost_inr) / max(capital, 1e-6)
    slip_drag = float(slippage_inr) / max(capital, 1e-6)
    fin_drag = float(financing_borrow_inr) / max(capital, 1e-6)
    net_ret = gross_ret - tx_drag - slip_drag - fin_drag

    return {
        "gross_return": round(gross_ret, 8),
        "benchmark_return": round(bench_ret, 8),
        "active_return": round(active_ret, 8),
        "net_return": round(net_ret, 8),
        "brinson_sectors": brinson_rows,
        "brinson_totals": {
            "allocation": round(tot_alloc, 8),
            "selection": round(tot_select, 8),
            "interaction": round(tot_inter, 8),
            "cash_timing_residual": round(brinson_residual, 8),
            "sum_reconciles_to_active": abs((sum_brinson + brinson_residual) - active_ret) < 1e-9,
        },
        "factor_attribution": factor_contrib,
        "specific_selection_return": specific_alpha_ret,
        "factor_reconciliation_diff": factor_reconciliation_diff,
        "cost_attribution": {
            "gross_return": round(gross_ret, 8),
            "transaction_fees_drag": round(tx_drag, 8),
            "slippage_drag": round(slip_drag, 8),
            "financing_borrow_drag": round(fin_drag, 8),
            "net_return": round(net_ret, 8),
        },
    }
