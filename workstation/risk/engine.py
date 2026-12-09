"""Independent pre-trade risk gate, drawdown ladder with hysteresis, sizing & layer toggles."""
from __future__ import annotations

import math
import uuid
from typing import Any, Literal

import numpy as np
from arch import arch_model
from pydantic import Field

from ..schemas import RiskEvent, StrictModel

SizingMethod = Literal["fixed_fractional", "ewma_vol", "garch_vol", "fractional_kelly"]

ALL_RISK_LAYERS = (
    "kill_switch",
    "short_policy_gate",
    "loss_limits",
    "drawdown_ladder",
    "exposure_limits",
    "liquidity_gate",
    "factor_limits",
    "vol_targeting",
)


class RiskLimits(StrictModel):
    per_position_cap: float = 0.25
    sector_cap: float = 0.50
    gross_cap: float = 1.0
    net_cap: float = 1.0
    leverage_cap: float = 1.5
    beta_cap: float = 1.5
    factor_exposure_cap: float = 2.0
    liquidity_pct_adv_cap: float = 0.15
    annual_vol_target: float = 0.20
    daily_loss_limit: float = 0.03
    weekly_loss_limit: float = 0.07
    monthly_loss_limit: float = 0.12
    drawdown_ladder: list[tuple[float, float]] = Field(
        default_factory=lambda: [
            (0.05, 0.75),
            (0.10, 0.50),
            (0.15, 0.25),
            (0.20, 0.00),
        ]
    )
    hysteresis_recovery: float = 0.02
    hard_kill_switch: bool = False
    enabled_layers: list[str] = Field(default_factory=lambda: list(ALL_RISK_LAYERS))


def compute_position_sizes(
    symbols: list[str],
    *,
    method: SizingMethod = "ewma_vol",
    returns_history: np.ndarray | None = None,
    signals: dict[str, float] | None = None,
    stop_distances: dict[str, float] | None = None,
    risk_budget_per_trade: float = 0.01,
    target_vol_annual: float = 0.15,
    kelly_fraction: float = 0.25,
    kelly_cap: float = 0.20,
    ewma_lambda: float = 0.94,
) -> dict[str, float]:
    """Compute baseline risk-sized weights via fixed fractional, EWMA vol, GARCH(1,1) vol, or capped Kelly."""
    n = len(symbols)
    if n == 0:
        return {}
    sigs = {s: float((signals or {}).get(s, 1.0)) for s in symbols}
    out: dict[str, float] = {}

    if method == "fixed_fractional":
        for s in symbols:
            stop = max(float((stop_distances or {}).get(s, 0.04)), 0.005)
            sgn = 1.0 if sigs[s] >= 0 else -1.0
            out[s] = sgn * min(risk_budget_per_trade / stop, kelly_cap)
        return out

    if returns_history is None or len(returns_history) < 15:
        return {s: (1.0 if sigs[s] >= 0 else -1.0) / n for s in symbols}

    ret_mat = np.asarray(returns_history, dtype=float)
    per_asset_target = target_vol_annual / math.sqrt(max(n, 1))

    for i, s in enumerate(symbols):
        r = ret_mat[:, i]
        r = r[np.isfinite(r)]
        if len(r) < 10:
            out[s] = 0.0
            continue
        sgn = 1.0 if sigs[s] >= 0 else -1.0
        if method == "ewma_vol":
            var = float(np.var(r[: min(20, len(r))], ddof=1))
            for rv in r:
                var = ewma_lambda * var + (1.0 - ewma_lambda) * (float(rv) ** 2)
            ann_vol = math.sqrt(max(var, 1e-8) * 252.0)
            out[s] = sgn * min(per_asset_target / ann_vol, 0.50)
        elif method == "garch_vol":
            try:
                am = arch_model(r * 100.0, vol="Garch", p=1, q=1, dist="normal", rescale=False)
                fit_res = am.fit(disp="off", show_warning=False)
                fcast = fit_res.forecast(horizon=1)
                next_var_pct = float(fcast.variance.iloc[-1, 0])
                ann_vol = math.sqrt(max(next_var_pct / 10000.0, 1e-8) * 252.0)
            except (ValueError, RuntimeError):
                ann_vol = float(np.std(r, ddof=1)) * math.sqrt(252.0)
            out[s] = sgn * min(per_asset_target / max(ann_vol, 1e-4), 0.50)
        elif method == "fractional_kelly":
            mu_d = float(np.mean(r))
            var_d = float(np.var(r, ddof=1))
            raw_k = (mu_d / var_d) if var_d > 1e-8 else 0.0
            capped = float(np.clip(abs(raw_k) * kelly_fraction, 0.0, kelly_cap))
            out[s] = sgn * capped
        else:
            raise ValueError(f"Unknown sizing method: {method}")
    return out


class RiskEngine:
    """Stateful independent risk veto engine enforcing loss limits, drawdown hysteresis & exposure caps."""

    def __init__(self, limits: RiskLimits | None = None):
        self.limits = limits or RiskLimits()
        self._active_dd_tier: float = 0.0
        self._active_budget: float = 1.0

    def reset_state(self) -> None:
        self._active_dd_tier = 0.0
        self._active_budget = 1.0

    def _drawdown_budget_with_hysteresis(self, drawdown: float) -> float:
        ladder = sorted(self.limits.drawdown_ladder, key=lambda x: x[0])
        target_budget = 1.0
        triggered_tier = 0.0
        for dd_thr, mult in ladder:
            if drawdown >= dd_thr:
                target_budget = mult
                triggered_tier = dd_thr
        if target_budget < self._active_budget:
            self._active_dd_tier = triggered_tier
            self._active_budget = target_budget
        elif drawdown < max(0.0, self._active_dd_tier - self.limits.hysteresis_recovery):
            # Stepwise gradual restore when drawdown improves cleanly past hysteresis band
            self._active_dd_tier = triggered_tier
            self._active_budget = target_budget
        return float(self._active_budget)

    def evaluate_targets(
        self,
        proposed_weights: dict[str, float],
        *,
        timestamp: str,
        capital: float = 100000.0,
        drawdown: float = 0.0,
        daily_return: float = 0.0,
        weekly_return: float = 0.0,
        monthly_return: float = 0.0,
        sector_map: dict[str, str] | None = None,
        adv_inr: dict[str, float] | None = None,
        betas: dict[str, float] | None = None,
        factor_exposures: dict[str, dict[str, float]] | None = None,
        cov_matrix: np.ndarray | None = None,
        symbols_order: list[str] | None = None,
        short_leg_policy: str = "LONG_ONLY",
        borrow_verified: dict[str, bool] | None = None,
        enabled_layers_override: list[str] | None = None,
    ) -> dict[str, Any]:
        layers = set(enabled_layers_override if enabled_layers_override is not None else self.limits.enabled_layers)
        sec_map = sector_map or {}
        events: list[dict[str, Any]] = []
        w = {k: float(v) for k, v in proposed_weights.items()}

        def _log_event(rule: str, verdict: str, inst: str, req_v: float, app_v: float, lim_v: float | None, act_v: float | None, reason: str) -> None:
            events.append(
                RiskEvent(
                    event_id=uuid.uuid4().hex[:12],
                    timestamp=timestamp,
                    rule=rule,
                    verdict=verdict,  # type: ignore[arg-type]
                    instrument_id=inst,
                    requested_size=req_v,
                    approved_size=app_v,
                    limit_value=lim_v,
                    actual_value=act_v,
                    reason=reason,
                ).model_dump()
            )

        # 1. Hard Kill Switch
        if "kill_switch" in layers and self.limits.hard_kill_switch:
            gross_req = sum(abs(v) for v in w.values())
            _log_event("kill_switch", "HALTED", "PORTFOLIO", gross_req, 0.0, 0.0, 1.0, "Hard kill switch engaged")
            return {
                "approved_weights": {k: 0.0 for k in w},
                "rejected_symbols": sorted(w.keys()),
                "risk_events": events,
                "budget_multiplier": 0.0,
                "halted": True,
            }

        # 2. Loss Limits (Daily / Weekly / Monthly)
        if "loss_limits" in layers:
            for nm, ret_v, cap_v in (
                ("daily_loss_limit", -daily_return, self.limits.daily_loss_limit),
                ("weekly_loss_limit", -weekly_return, self.limits.weekly_loss_limit),
                ("monthly_loss_limit", -monthly_return, self.limits.monthly_loss_limit),
            ):
                if ret_v > cap_v:
                    gross_req = sum(abs(v) for v in w.values())
                    _log_event(nm, "HALTED", "PORTFOLIO", gross_req, 0.0, cap_v, ret_v, f"{nm} breached ({ret_v:.4f} > {cap_v:.4f})")
                    return {
                        "approved_weights": {k: 0.0 for k in w},
                        "rejected_symbols": sorted(w.keys()),
                        "risk_events": events,
                        "budget_multiplier": 0.0,
                        "halted": True,
                    }

        # 3. Short-Leg Cash-Equity Policy Gate
        rejected_syms: list[str] = []
        if "short_policy_gate" in layers:
            for sym, val in list(w.items()):
                if val < -1e-9:
                    has_borrow = bool((borrow_verified or {}).get(sym, False))
                    if short_leg_policy == "LONG_ONLY" and not has_borrow:
                        _log_event(
                            "short_policy_gate",
                            "REJECTED",
                            sym,
                            val,
                            0.0,
                            0.0,
                            val,
                            "Overnight cash-equity short prohibited without verified borrow or FUTURES/INTRADAY mode",
                        )
                        w[sym] = 0.0
                        rejected_syms.append(sym)

        # 4. Drawdown Ladder with Hysteresis
        budget_mult = 1.0
        if "drawdown_ladder" in layers:
            budget_mult = self._drawdown_budget_with_hysteresis(drawdown)
            if budget_mult < 1.0 - 1e-9:
                gross_req = sum(abs(v) for v in w.values())
                for s in w:
                    w[s] *= budget_mult
                verdict = "HALTED" if budget_mult <= 1e-9 else "REDUCED"
                _log_event(
                    "drawdown_ladder",
                    verdict,
                    "PORTFOLIO",
                    gross_req,
                    gross_req * budget_mult,
                    self.limits.drawdown_ladder[0][0],
                    drawdown,
                    f"Drawdown ladder active at {drawdown:.2%}: budget scaled to {budget_mult:.2f}x",
                )

        # 5. Per-Position Cap & Liquidity Gate
        for sym in sorted(w.keys()):
            req_w = w[sym]
            if "exposure_limits" in layers and abs(req_w) > self.limits.per_position_cap + 1e-9:
                app_w = math.copysign(self.limits.per_position_cap, req_w)
                w[sym] = app_w
                _log_event("per_position_cap", "REDUCED", sym, req_w, app_w, self.limits.per_position_cap, abs(req_w), "Weight capped at per_position_cap")

            if "liquidity_gate" in layers and adv_inr and sym in adv_inr:
                liq_cap = (self.limits.liquidity_pct_adv_cap * float(adv_inr[sym])) / max(capital, 1.0)
                if abs(w[sym]) > liq_cap + 1e-9:
                    req_l = w[sym]
                    app_l = math.copysign(liq_cap, req_l)
                    w[sym] = app_l
                    verdict = "REJECTED" if liq_cap <= 1e-9 else "REDUCED"
                    if verdict == "REJECTED":
                        rejected_syms.append(sym)
                    _log_event("liquidity_gate", verdict, sym, req_l, app_l, liq_cap, abs(req_l), "Exceeds ADV liquidity participation ceiling")

        # 6. Sector Cap, Gross/Net & Beta Cap
        if "exposure_limits" in layers:
            by_sec: dict[str, list[str]] = {}
            for s in w:
                by_sec.setdefault(sec_map.get(s, "Unclassified"), []).append(s)
            for sec, s_list in sorted(by_sec.items()):
                sec_gross = sum(abs(w[s]) for s in s_list)
                if sec_gross > self.limits.sector_cap + 1e-9:
                    sc = self.limits.sector_cap / sec_gross
                    for s in s_list:
                        w[s] *= sc
                    _log_event("sector_cap", "REDUCED", sec, sec_gross, self.limits.sector_cap, self.limits.sector_cap, sec_gross, f"Sector gross {sec_gross:.3f} scaled to {self.limits.sector_cap:.3f}")

            gross_now = sum(abs(v) for v in w.values())
            max_g = min(self.limits.gross_cap, self.limits.leverage_cap)
            if gross_now > max_g + 1e-9:
                sc = max_g / gross_now
                for s in w:
                    w[s] *= sc
                _log_event("gross_cap", "REDUCED", "PORTFOLIO", gross_now, max_g, max_g, gross_now, "Gross exposure capped")

            net_now = sum(w.values())
            if abs(net_now) > self.limits.net_cap + 1e-9:
                sc = self.limits.net_cap / abs(net_now)
                for s in w:
                    w[s] *= sc
                _log_event("net_cap", "REDUCED", "PORTFOLIO", net_now, math.copysign(self.limits.net_cap, net_now), self.limits.net_cap, abs(net_now), "Net exposure capped")

            if betas:
                p_beta = sum(w[s] * float(betas.get(s, 1.0)) for s in w)
                if abs(p_beta) > self.limits.beta_cap + 1e-9:
                    sc = self.limits.beta_cap / abs(p_beta)
                    for s in w:
                        w[s] *= sc
                    _log_event("beta_cap", "REDUCED", "PORTFOLIO", p_beta, math.copysign(self.limits.beta_cap, p_beta), self.limits.beta_cap, abs(p_beta), "Portfolio beta capped")

        # 7. Factor Exposure Limits
        if "factor_limits" in layers and factor_exposures:
            factor_names = sorted({fn for mp in factor_exposures.values() for fn in mp})
            for fn in factor_names:
                f_exp = sum(w[s] * float(factor_exposures.get(s, {}).get(fn, 0.0)) for s in w)
                if abs(f_exp) > self.limits.factor_exposure_cap + 1e-9:
                    sc = self.limits.factor_exposure_cap / abs(f_exp)
                    for s in w:
                        w[s] *= sc
                    _log_event("factor_exposure_cap", "REDUCED", fn, f_exp, math.copysign(self.limits.factor_exposure_cap, f_exp), self.limits.factor_exposure_cap, abs(f_exp), f"Factor {fn} exposure exceeded limit")

        # 8. Volatility Targeting
        if "vol_targeting" in layers and cov_matrix is not None:
            syms_ord = symbols_order or sorted(w.keys())
            w_vec = np.array([w.get(s, 0.0) for s in syms_ord], dtype=float)
            if cov_matrix.shape == (len(syms_ord), len(syms_ord)):
                ann_vol = math.sqrt(max(float(w_vec @ (cov_matrix * 252.0) @ w_vec), 0.0))
                if ann_vol > self.limits.annual_vol_target + 1e-9:
                    sc = self.limits.annual_vol_target / ann_vol
                    for s in w:
                        w[s] *= sc
                    _log_event("vol_targeting", "REDUCED", "PORTFOLIO", ann_vol, self.limits.annual_vol_target, self.limits.annual_vol_target, ann_vol, f"Portfolio annualized vol {ann_vol:.2%} scaled to target {self.limits.annual_vol_target:.2%}")

        return {
            "approved_weights": {k: round(float(v), 6) for k, v in w.items()},
            "rejected_symbols": sorted(set(rejected_syms)),
            "risk_events": events,
            "budget_multiplier": round(budget_mult, 6),
            "halted": False,
            "gross_approved": round(sum(abs(v) for v in w.values()), 6),
            "net_approved": round(sum(w.values()), 6),
        }


def ablate_risk_layers(
    proposed_weights: dict[str, float],
    *,
    limits: RiskLimits | None = None,
    **evaluate_kwargs: Any,
) -> dict[str, Any]:
    """Compare portfolio approved risk and gross exposure across full controls vs disabling each layer."""
    base_limits = limits or RiskLimits()
    results: dict[str, Any] = {}

    full_eng = RiskEngine(base_limits)
    full_res = full_eng.evaluate_targets(proposed_weights, **evaluate_kwargs)
    results["ALL_LAYERS_ON"] = {
        "gross_approved": full_res.get("gross_approved", 0.0),
        "event_count": len(full_res["risk_events"]),
        "halted": full_res["halted"],
    }

    none_eng = RiskEngine(base_limits)
    none_res = none_eng.evaluate_targets(proposed_weights, enabled_layers_override=[], **evaluate_kwargs)
    results["ALL_LAYERS_OFF"] = {
        "gross_approved": none_res.get("gross_approved", 0.0),
        "event_count": len(none_res["risk_events"]),
        "halted": none_res["halted"],
    }

    for layer in ALL_RISK_LAYERS:
        subset = [x for x in base_limits.enabled_layers if x != layer]
        eng = RiskEngine(base_limits)
        r = eng.evaluate_targets(proposed_weights, enabled_layers_override=subset, **evaluate_kwargs)
        results[f"WITHOUT_{layer}"] = {
            "gross_approved": r.get("gross_approved", 0.0),
            "event_count": len(r["risk_events"]),
            "halted": r["halted"],
            "gross_delta_vs_all_on": round(float(r.get("gross_approved", 0.0)) - float(full_res.get("gross_approved", 0.0)), 6),
        }
    return results
