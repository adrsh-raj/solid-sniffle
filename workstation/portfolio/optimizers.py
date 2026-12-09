"""Institutional portfolio optimisers with exact constraint verification, shadow prices & lot rounding."""
from __future__ import annotations

import math
from typing import Any, Literal

import cvxpy as cp
import numpy as np
from scipy.cluster.hierarchy import leaves_list, linkage
from scipy.optimize import minimize
from scipy.spatial.distance import squareform
from sklearn.covariance import LedoitWolf

from ..schemas import StrictModel

OptimizerName = Literal[
    "equal",
    "inverse_vol",
    "erc",
    "hrp",
    "shrinkage_mvo",
    "black_litterman",
    "cost_aware",
]


class PortfolioConstraints(StrictModel):
    per_name_cap: float = 0.25
    per_name_min: float = -0.25
    sector_cap: float = 0.60
    gross_cap: float = 1.0
    net_min: float = 0.0
    net_max: float = 1.0
    beta_min: float | None = -0.5
    beta_max: float | None = 1.5
    turnover_limit: float = 2.0
    liquidity_pct_adv: float = 0.15
    min_cash_weight: float = 0.0
    capital: float = 100000.0
    min_trade_inr: float = 0.0
    risk_aversion: float = 4.0
    turnover_penalty_bps: float = 15.0
    position_mode: Literal["LONG_ONLY", "INTRADAY", "FUTURES"] = "LONG_ONLY"


def _make_psd(cov: np.ndarray, floor: float = 1e-7) -> np.ndarray:
    sym = 0.5 * (cov + cov.T)
    vals, vecs = np.linalg.eigh(sym)
    vals = np.maximum(vals, floor)
    out = (vecs * vals) @ vecs.T
    return 0.5 * (out + out.T)


def _solve_hrp(cov: np.ndarray) -> np.ndarray:
    n = cov.shape[0]
    if n == 1:
        return np.array([1.0], dtype=float)
    std = np.sqrt(np.maximum(np.diag(cov), 1e-12))
    corr = np.clip(cov / np.outer(std, std), -1.0, 1.0)
    np.fill_diagonal(corr, 1.0)
    dist = np.sqrt(np.maximum(0.5 * (1.0 - corr), 0.0))
    np.fill_diagonal(dist, 0.0)
    link = linkage(squareform(dist, checks=False), method="single")
    sort_ix = list(leaves_list(link))

    weights = np.ones(n, dtype=float)
    clusters = [sort_ix]
    while clusters:
        next_clusters: list[list[int]] = []
        for sub in clusters:
            if len(sub) <= 1:
                continue
            mid = len(sub) // 2
            left, right = sub[:mid], sub[mid:]

            def _cluster_var(ix: list[int]) -> float:
                sub_cov = cov[np.ix_(ix, ix)]
                inv_diag = 1.0 / np.maximum(np.diag(sub_cov), 1e-12)
                ivp = inv_diag / inv_diag.sum()
                return float(ivp @ sub_cov @ ivp)

            v_l = _cluster_var(left)
            v_r = _cluster_var(right)
            alpha = 1.0 - v_l / max(v_l + v_r, 1e-12)
            weights[left] *= alpha
            weights[right] *= (1.0 - alpha)
            if len(left) > 1:
                next_clusters.append(left)
            if len(right) > 1:
                next_clusters.append(right)
        clusters = next_clusters

    s = float(weights.sum())
    return weights / s if s > 1e-12 else np.full(n, 1.0 / n)


def _solve_erc(cov: np.ndarray, lb: np.ndarray, ub: np.ndarray, gross_cap: float) -> np.ndarray:
    n = cov.shape[0]
    if n == 1:
        val = float(np.clip(gross_cap, lb[0], ub[0]))
        return np.array([val], dtype=float)
    x0 = np.clip(np.full(n, min(gross_cap, 1.0) / n), np.maximum(lb, 0.0), ub)
    if x0.sum() <= 1e-9:
        return x0

    def _obj(w: np.ndarray) -> float:
        port_var = float(w @ cov @ w)
        if port_var <= 1e-14:
            return 0.0
        rc = w * (cov @ w)
        target = port_var / n
        return float(np.sum((rc - target) ** 2)) * 1e6

    bounds = [(max(float(lo), 0.0), float(hi)) for lo, hi in zip(lb, ub)]
    cons = [{"type": "eq", "fun": lambda w: float(np.sum(w)) - min(gross_cap, float(np.sum(ub)))}]
    res = minimize(_obj, x0, method="SLSQP", bounds=bounds, constraints=cons, options={"maxiter": 400, "ftol": 1e-10})
    w_out = res.x if res.success else x0
    return np.clip(w_out, np.maximum(lb, 0.0), ub)


def _compute_bounds_and_checks(
    symbols: list[str],
    constraints: PortfolioConstraints,
    sector_map: dict[str, str],
    adv_inr: dict[str, float],
    short_borrow: dict[str, bool] | None,
) -> tuple[np.ndarray, np.ndarray, dict[str, list[int]], list[str]]:
    n = len(symbols)
    lb = np.full(n, constraints.per_name_min, dtype=float)
    ub = np.full(n, constraints.per_name_cap, dtype=float)
    reasons: list[str] = []

    for i, sym in enumerate(symbols):
        if sym in adv_inr and adv_inr[sym] >= 0.0:
            liq_cap = (constraints.liquidity_pct_adv * float(adv_inr[sym])) / constraints.capital
            ub[i] = min(ub[i], liq_cap)
            lb[i] = max(lb[i], -liq_cap)
        can_short = bool(
            constraints.position_mode in ("FUTURES", "INTRADAY")
            or (short_borrow is not None and bool(short_borrow.get(sym, False)))
        )
        if not can_short:
            lb[i] = max(lb[i], 0.0)
        if ub[i] < lb[i] - 1e-12:
            reasons.append(f"infeasible_bounds:{sym}")
            ub[i] = max(0.0, lb[i])

    sector_groups: dict[str, list[int]] = {}
    for i, sym in enumerate(symbols):
        sec = sector_map.get(sym, "Unclassified")
        sector_groups.setdefault(sec, []).append(i)
    return lb, ub, sector_groups, reasons


def _audit_constraints(
    w: np.ndarray,
    symbols: list[str],
    constraints: PortfolioConstraints,
    lb: np.ndarray,
    ub: np.ndarray,
    sector_groups: dict[str, list[int]],
    w_prev: np.ndarray,
    betas: np.ndarray | None,
) -> tuple[dict[str, float], list[str], bool]:
    residuals: dict[str, float] = {}
    binding: list[str] = []
    tol = 1e-4

    # Per-name upper/lower
    max_name_violation = 0.0
    for i, sym in enumerate(symbols):
        hi_ex = float(w[i] - ub[i])
        lo_ex = float(lb[i] - w[i])
        max_name_violation = max(max_name_violation, hi_ex, lo_ex)
        if abs(w[i] - ub[i]) < tol and ub[i] > 0:
            binding.append(f"name_cap:{sym}")
        if abs(w[i] - lb[i]) < tol and lb[i] < 0:
            binding.append(f"name_short_cap:{sym}")
    residuals["per_name_max_violation"] = max(0.0, max_name_violation)

    # Sector caps
    sec_viol = 0.0
    for sec, idxs in sector_groups.items():
        gross_sec = float(np.sum(np.abs(w[idxs])))
        net_sec = float(abs(np.sum(w[idxs])))
        sec_viol = max(sec_viol, gross_sec - constraints.sector_cap, net_sec - constraints.sector_cap)
        if abs(gross_sec - constraints.sector_cap) < tol:
            binding.append(f"sector_cap:{sec}")
    residuals["sector_cap_max_violation"] = max(0.0, sec_viol)

    gross = float(np.sum(np.abs(w)))
    net = float(np.sum(w))
    gross_cap_eff = min(constraints.gross_cap, max(0.0, 1.0 - constraints.min_cash_weight) if constraints.position_mode == "LONG_ONLY" else constraints.gross_cap)
    residuals["gross_violation"] = max(0.0, gross - gross_cap_eff)
    if abs(gross - gross_cap_eff) < tol:
        binding.append("gross_cap")

    net_viol = max(0.0, constraints.net_min - net, net - constraints.net_max)
    residuals["net_violation"] = net_viol
    if abs(net - constraints.net_min) < tol:
        binding.append("net_min")
    if abs(net - constraints.net_max) < tol:
        binding.append("net_max")

    turnover = float(np.sum(np.abs(w - w_prev)))
    residuals["turnover_violation"] = max(0.0, turnover - constraints.turnover_limit)
    if abs(turnover - constraints.turnover_limit) < tol:
        binding.append("turnover_limit")

    cash_w = 1.0 - float(np.sum(w))
    residuals["min_cash_violation"] = max(0.0, constraints.min_cash_weight - cash_w)
    if abs(cash_w - constraints.min_cash_weight) < tol and constraints.min_cash_weight > 0:
        binding.append("min_cash_weight")

    if betas is not None and (constraints.beta_min is not None or constraints.beta_max is not None):
        p_beta = float(w @ betas)
        b_viol = 0.0
        if constraints.beta_min is not None:
            b_viol = max(b_viol, constraints.beta_min - p_beta)
            if abs(p_beta - constraints.beta_min) < tol:
                binding.append("beta_min")
        if constraints.beta_max is not None:
            b_viol = max(b_viol, p_beta - constraints.beta_max)
            if abs(p_beta - constraints.beta_max) < tol:
                binding.append("beta_max")
        residuals["beta_violation"] = max(0.0, b_viol)

    feasible = all(v <= 1e-4 for v in residuals.values())
    return residuals, sorted(set(binding)), feasible


def _round_executable(
    w_cont: np.ndarray,
    symbols: list[str],
    constraints: PortfolioConstraints,
    prices: dict[str, float],
    lot_sizes: dict[str, int],
    lb: np.ndarray,
    ub: np.ndarray,
    sector_groups: dict[str, list[int]],
    w_prev: np.ndarray,
    betas: np.ndarray | None,
) -> tuple[dict[str, int], np.ndarray, bool, str]:
    """Round continuous weights to discrete lots & min_trade while guaranteeing hard caps are never broken."""
    cap = float(constraints.capital)
    n = len(symbols)
    shares = np.zeros(n, dtype=int)

    for i, sym in enumerate(symbols):
        px = float(prices.get(sym, 0.0))
        lot = max(1, int(lot_sizes.get(sym, 1)))
        if px <= 0 or not math.isfinite(px):
            shares[i] = 0
            continue
        target_notional = float(w_cont[i]) * cap
        delta_notional = abs(float(w_cont[i] - w_prev[i])) * cap
        if delta_notional < constraints.min_trade_inr:
            # Stay at previous integer lot-aligned share count within min_trade threshold
            prev_sh = round((float(w_prev[i]) * cap) / (px * lot)) * lot
            shares[i] = prev_sh
            continue
        raw_lots = target_notional / (px * lot)
        # Floor toward zero so lot rounding NEVER expands risk beyond continuous target!
        rounded_lots = math.floor(raw_lots) if raw_lots >= 0 else math.ceil(raw_lots)
        shares[i] = rounded_lots * lot

    w_exec = np.array(
        [(shares[i] * float(prices.get(symbols[i], 0.0))) / cap for i in range(n)],
        dtype=float,
    )

    _, _, feasible = _audit_constraints(w_exec, symbols, constraints, lb, ub, sector_groups, w_prev, betas)
    if feasible:
        return {s: int(shares[i]) for i, s in enumerate(symbols)}, w_exec, True, "executable_feasible"

    # If lot flooring dropped net exposure just below net_min, allocate discrete +1 lots within remaining headroom
    def _no_upper_breach(w_cand: np.ndarray) -> bool:
        r_chk, _, _ = _audit_constraints(w_cand, symbols, constraints, lb, ub, sector_groups, w_prev, betas)
        return (
            r_chk.get("per_name_max_violation", 0.0) <= 1e-4
            and r_chk.get("sector_cap_max_violation", 0.0) <= 1e-4
            and r_chk.get("gross_violation", 0.0) <= 1e-4
            and r_chk.get("turnover_violation", 0.0) <= 1e-4
            and r_chk.get("min_cash_violation", 0.0) <= 1e-4
            and float(np.sum(w_cand)) <= constraints.net_max + 1e-4
        )

    for _ in range(200):
        if float(np.sum(w_exec)) >= constraints.net_min - 1e-4:
            break
        candidates = sorted(range(n), key=lambda i: float(w_cont[i] - w_exec[i]), reverse=True)
        added = False
        for idx_c in candidates:
            px = float(prices.get(symbols[idx_c], 0.0))
            lot = max(1, int(lot_sizes.get(symbols[idx_c], 1)))
            if px <= 0:
                continue
            w_cand = w_exec.copy()
            w_cand[idx_c] = ((shares[idx_c] + lot) * px) / cap
            if _no_upper_breach(w_cand):
                shares[idx_c] += lot
                w_exec = w_cand
                added = True
                break
        if not added:
            break

    # Iterative safe risk-shedding fallback: trim largest offending lot step-by-step toward cash!
    for _ in range(500):
        _, _, ok = _audit_constraints(w_exec, symbols, constraints, lb, ub, sector_groups, w_prev, betas)
        if ok:
            return {s: int(shares[i]) for i, s in enumerate(symbols)}, w_exec, True, "executable_feasible"
        nz = np.where(shares != 0)[0]
        if len(nz) == 0:
            break
        pick = int(nz[np.argmax(np.abs(w_exec[nz]))])
        lot = max(1, int(lot_sizes.get(symbols[pick], 1)))
        if shares[pick] > 0:
            shares[pick] = max(0, shares[pick] - lot)
        else:
            shares[pick] = min(0, shares[pick] + lot)
        w_exec[pick] = (shares[pick] * float(prices.get(symbols[pick], 0.0))) / cap

    _, _, ok = _audit_constraints(w_exec, symbols, constraints, lb, ub, sector_groups, w_prev, betas)
    if ok:
        return {s: int(shares[i]) for i, s in enumerate(symbols)}, w_exec, True, "safe_lot_trim_fallback"

    # Absolute fail-safe: hold 100% cash rather than violating hard risk caps
    zero_sh = {s: 0 for s in symbols}
    return zero_sh, np.zeros(n, dtype=float), False, "infeasible_held_cash"


def optimize_portfolio(
    returns_window: np.ndarray,
    symbols: list[str],
    *,
    method: OptimizerName = "shrinkage_mvo",
    expected_returns: dict[str, float] | None = None,
    signals: dict[str, float] | None = None,
    matured_ic: float | None = None,
    constraints: PortfolioConstraints | None = None,
    sector_map: dict[str, str] | None = None,
    adv_inr: dict[str, float] | None = None,
    prices: dict[str, float] | None = None,
    lot_sizes: dict[str, int] | None = None,
    prev_weights: dict[str, float] | None = None,
    betas: dict[str, float] | None = None,
    short_borrow: dict[str, bool] | None = None,
    asset_cost_bps: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Compute optimal continuous & executable lot-rounded portfolio weights with solver diagnostics & shadow prices."""
    cons = constraints or PortfolioConstraints()
    n = len(symbols)
    if n == 0:
        raise ValueError("At least one symbol is required for portfolio optimization")
    ret_mat = np.asarray(returns_window, dtype=float)
    if ret_mat.ndim != 2 or ret_mat.shape[1] != n or ret_mat.shape[0] < 3:
        raise ValueError("returns_window must have shape (T>=3, N_symbols)")
    if not np.all(np.isfinite(ret_mat)):
        raise ValueError("returns_window contains non-finite values")

    sec_map = sector_map or {}
    adv_map = adv_inr or {}
    px_map = prices or {s: 100.0 for s in symbols}
    lot_map = lot_sizes or {s: 1 for s in symbols}
    w_prev = np.array([float((prev_weights or {}).get(s, 0.0)) for s in symbols], dtype=float)
    beta_vec = np.array([float(betas[s]) for s in symbols], dtype=float) if betas else None

    try:
        lw_cov = LedoitWolf().fit(ret_mat).covariance_
    except (ValueError, np.linalg.LinAlgError):
        lw_cov = np.cov(ret_mat.T, ddof=1) if n > 1 else np.array([[float(np.var(ret_mat, ddof=1))]])
    cov = _make_psd(np.atleast_2d(lw_cov))

    # Build expected return vector
    sig_vec = np.array([float((signals or {}).get(s, 0.0)) for s in symbols], dtype=float)
    vol_vec = np.sqrt(np.maximum(np.diag(cov), 1e-8))
    if expected_returns is not None:
        mu = np.array([float(expected_returns.get(s, 0.0)) for s in symbols], dtype=float)
    elif signals is not None:
        ic_scale = max(0.01, min(abs(float(matured_ic)) if matured_ic is not None else 0.05, 0.50))
        mu = sig_vec * vol_vec * ic_scale * math.sqrt(252.0)
    else:
        mu = np.mean(ret_mat, axis=0) * 252.0

    lb, ub, sector_groups, bound_issues = _compute_bounds_and_checks(
        symbols, cons, sec_map, adv_map, short_borrow
    )
    gross_cap_eff = min(
        cons.gross_cap,
        max(0.0, 1.0 - cons.min_cash_weight) if cons.position_mode == "LONG_ONLY" else cons.gross_cap,
    )

    shadow_prices: dict[str, float] = {}
    solver_status = "optimal"

    # Step 1: Method-specific unconstrained / view preparation or convex CVXPY solve
    if method == "black_litterman":
        # Prior market equilibrium weights proportional to inverse variance (or equal weight on universe)
        w_eq = (1.0 / np.maximum(np.diag(cov), 1e-8))
        w_eq /= w_eq.sum()
        tau = 0.05
        delta = cons.risk_aversion
        pi_eq = delta * (cov @ w_eq)
        # Active signal views P = I, confidence calibrated cleanly from matured IC
        ic_conf = max(0.02, min(abs(float(matured_ic)) if matured_ic is not None else 0.08, 0.50))
        q_views = sig_vec * vol_vec * ic_conf * math.sqrt(252.0)
        tau_cov = tau * cov
        omega_diag = np.maximum(np.diag(tau_cov) * ((1.0 / ic_conf) - 1.0), 1e-6)
        inv_tau_cov = np.linalg.inv(tau_cov)
        inv_omega = np.diag(1.0 / omega_diag)
        post_prec = inv_tau_cov + inv_omega
        mu = np.linalg.solve(post_prec, inv_tau_cov @ pi_eq + inv_omega @ q_views)

    # CVXPY constrained optimization helper for convex objectives
    def _solve_cvxpy(
        target_vec: np.ndarray | None = None,
        expected_mu: np.ndarray | None = None,
        cost_aware: bool = False,
    ) -> tuple[np.ndarray, str, dict[str, float]]:
        w_var = cp.Variable(n)
        named_cons: list[tuple[str, Any]] = [
            ("per_name_ub", w_var <= ub),
            ("per_name_lb", w_var >= lb),
            ("gross_cap", cp.norm1(w_var) <= gross_cap_eff),
            ("net_max", cp.sum(w_var) <= min(cons.net_max, 1.0 - cons.min_cash_weight)),
            ("net_min", cp.sum(w_var) >= cons.net_min),
            ("turnover_limit", cp.norm1(w_var - w_prev) <= cons.turnover_limit),
        ]
        for sec, idxs in sector_groups.items():
            named_cons.append((f"sector_cap:{sec}", cp.norm1(w_var[idxs]) <= cons.sector_cap))
        if beta_vec is not None and cons.beta_max is not None:
            named_cons.append(("beta_max", w_var @ beta_vec <= cons.beta_max))
        if beta_vec is not None and cons.beta_min is not None:
            named_cons.append(("beta_min", w_var @ beta_vec >= cons.beta_min))

        if target_vec is not None:
            obj = cp.Minimize(cp.sum_squares(w_var - target_vec))
        else:
            mu_eff = expected_mu if expected_mu is not None else np.zeros(n)
            quad_risk = cons.risk_aversion * cp.quad_form(w_var, cp.psd_wrap(cov * 252.0))
            if cost_aware:
                bps_arr = np.array(
                    [float((asset_cost_bps or {}).get(s, cons.turnover_penalty_bps)) * 1e-4 for s in symbols],
                    dtype=float,
                )
                tx_cost = cp.sum(cp.multiply(bps_arr, cp.abs(w_var - w_prev)))
                obj = cp.Maximize(mu_eff @ w_var - quad_risk - tx_cost)
            else:
                obj = cp.Maximize(mu_eff @ w_var - quad_risk)

        prob = cp.Problem(obj, [c for _, c in named_cons])
        try:
            prob.solve(solver=cp.CLARABEL)
        except cp.SolverError:
            prob.solve(solver=cp.SCS)

        duals: dict[str, float] = {}
        if prob.status in (cp.OPTIMAL, cp.OPTIMAL_INACCURATE) and w_var.value is not None:
            for cname, con_obj in named_cons:
                dv = con_obj.dual_value
                if dv is not None:
                    arr = np.asarray(dv, dtype=float)
                    val = float(np.max(np.abs(arr))) if arr.size else 0.0
                    if math.isfinite(val):
                        duals[cname] = round(val, 6)
            return np.asarray(w_var.value, dtype=float), str(prob.status), duals
        return np.zeros(n, dtype=float), f"infeasible:{prob.status}", {}

    if method == "equal":
        signs = np.where(sig_vec != 0, np.sign(sig_vec), 1.0)
        raw_t = signs * (gross_cap_eff / n)
        w_cont, solver_status, shadow_prices = _solve_cvxpy(target_vec=raw_t)
    elif method == "inverse_vol":
        signs = np.where(sig_vec != 0, np.sign(sig_vec), 1.0)
        iv = (1.0 / np.maximum(vol_vec, 1e-6)) * signs
        iv /= max(float(np.sum(np.abs(iv))), 1e-12)
        raw_t = iv * gross_cap_eff
        w_cont, solver_status, shadow_prices = _solve_cvxpy(target_vec=raw_t)
    elif method == "erc":
        raw_erc = _solve_erc(cov * 252.0, lb, ub, gross_cap_eff)
        w_cont, solver_status, shadow_prices = _solve_cvxpy(target_vec=raw_erc)
    elif method == "hrp":
        raw_hrp = _solve_hrp(cov * 252.0) * min(gross_cap_eff, cons.net_max)
        w_cont, solver_status, shadow_prices = _solve_cvxpy(target_vec=raw_hrp)
    elif method in ("shrinkage_mvo", "black_litterman"):
        w_cont, solver_status, shadow_prices = _solve_cvxpy(expected_mu=mu, cost_aware=False)
    elif method == "cost_aware":
        w_cont, solver_status, shadow_prices = _solve_cvxpy(expected_mu=mu, cost_aware=True)
    else:
        raise ValueError(f"Unknown optimizer method: {method}")

    if solver_status.startswith("infeasible") or cons.net_min > cons.net_max or bool(bound_issues):
        # Deterministic safe cash hold on infeasibility
        zero_w = {s: 0.0 for s in symbols}
        zero_sh = {s: 0 for s in symbols}
        return {
            "method": method,
            "solver_status": "infeasible_held_cash",
            "feasible": False,
            "continuous_weights": zero_w,
            "executable_weights": zero_w,
            "executable_shares": zero_sh,
            "cash_weight": 1.0,
            "gross_exposure": 0.0,
            "net_exposure": 0.0,
            "binding_constraints": ["infeasible_constraints_cash_fallback"],
            "constraint_residuals": {"infeasibility_issues": bound_issues or ["problem_infeasible"]},
            "shadow_prices": {},
            "cov_matrix": cov.tolist(),
        }

    # Verify continuous & executable rounded constraints independently!
    _, cont_binding, cont_ok = _audit_constraints(w_cont, symbols, cons, lb, ub, sector_groups, w_prev, beta_vec)
    exec_shares, w_exec, exec_ok, exec_status = _round_executable(
        w_cont, symbols, cons, px_map, lot_map, lb, ub, sector_groups, w_prev, beta_vec
    )
    exec_resids, exec_binding, _ = _audit_constraints(w_exec, symbols, cons, lb, ub, sector_groups, w_prev, beta_vec)

    final_feasible = bool(cont_ok and exec_ok)
    all_binding = sorted(set(cont_binding + exec_binding))

    return {
        "method": method,
        "solver_status": f"{solver_status}|{exec_status}" if not final_feasible else solver_status,
        "executable_status": exec_status,
        "feasible": final_feasible,
        "continuous_weights": {s: round(float(w_cont[i]), 6) for i, s in enumerate(symbols)},
        "executable_weights": {s: round(float(w_exec[i]), 6) for i, s in enumerate(symbols)},
        "executable_shares": exec_shares,
        "cash_weight": round(float(1.0 - np.sum(w_exec)), 6),
        "gross_exposure": round(float(np.sum(np.abs(w_exec))), 6),
        "net_exposure": round(float(np.sum(w_exec)), 6),
        "turnover": round(float(np.sum(np.abs(w_exec - w_prev))), 6),
        "binding_constraints": all_binding,
        "constraint_residuals": {k: round(float(v), 8) for k, v in exec_resids.items()},
        "shadow_prices": shadow_prices,
        "cov_matrix": cov.tolist(),
        "expected_returns_annual": {s: round(float(mu[i]), 6) for i, s in enumerate(symbols)},
    }
