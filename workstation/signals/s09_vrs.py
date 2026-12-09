"""S09 — Volatility Regime Switcher (forward-filtered HMM & transparent rule alternative)."""
from __future__ import annotations

import math
from typing import Any, ClassVar

import numpy as np
import pandas as pd
from hmmlearn.hmm import GaussianHMM
from pydantic import BaseModel, Field
from scipy.special import logsumexp
from scipy.stats import skew
from sklearn.preprocessing import StandardScaler

from .base import StrategyPlugin, clean_optional_float


class S09Parameters(BaseModel):
    n_states: int = Field(2, ge=2, le=3)
    vol_window: int = Field(20, ge=5, le=120)
    skew_window: int = Field(60, ge=15, le=252)
    min_train_bars: int = Field(60, ge=30, le=500)
    refit_every: int = Field(20, ge=5, le=120)
    seed: int = Field(42, ge=0, le=1000000)
    mode: str = Field("hmm", pattern="^(hmm|rule)$")
    high_vol_trend_weight: float = Field(0.25, ge=0.0, le=1.0)
    low_vol_trend_weight: float = Field(0.80, ge=0.0, le=1.0)


def _forward_filter_last(hmm_model: GaussianHMM, obs_scaled: np.ndarray) -> np.ndarray:
    """Strictly causal forward alpha pass over obs_scaled[0..t]; NEVER uses backward smoothing or Viterbi."""
    log_frameprob = hmm_model._compute_log_likelihood(obs_scaled)
    log_start = np.log(np.maximum(hmm_model.startprob_, 1e-12))
    log_trans = np.log(np.maximum(hmm_model.transmat_, 1e-12))

    log_alpha = log_start + log_frameprob[0]
    log_alpha -= logsumexp(log_alpha)
    for t in range(1, len(log_frameprob)):
        # log_alpha_next[j] = logsumexp_i(log_alpha[i] + log_trans[i, j]) + log_frameprob[t, j]
        pred = logsumexp(log_alpha[:, None] + log_trans, axis=0)
        log_alpha = pred + log_frameprob[t]
        log_alpha -= logsumexp(log_alpha)
    probs = np.exp(log_alpha)
    probs /= probs.sum()
    return probs


class S09VolatilityRegimeSwitcher(StrategyPlugin):
    strategy_id = "S09"
    name = "Volatility Regime Switcher"
    version = "1.0.0"
    params_schema = S09Parameters
    search_space: ClassVar[dict[str, Any]] = {
        "n_states": [2, 3],
        "vol_window": [15, 20, 30],
        "mode": ["hmm", "rule"],
    }
    hypothesis = "Equity market regimes transition persistently between calm trending states and volatile mean-reverting/stress states."
    economic_rationale = "During low realized-vol regimes liquidity depth supports trend continuation; volatility spikes create forced liquidation and short-horizon reversion."
    formulas = "Features=[sigma_20d(r), skew_60d(r), VIX]; Forward filter P(S_t | x_{1:t}) sorted by training volatility; trend_w = E_t[w(S)]."
    required_datasets = ("ohlcv",)
    optional_datasets = ("india_vix",)
    warmup_bars = 65
    holding_horizon = "5d-20d regime overlay"
    execution_timing = "Computed at close t using forward-filtered state <= t; applied from open t+1."
    supported_position_modes = ("LONG_ONLY", "FUTURES")
    output_type = "overlay"
    explainability_fields = ("regime_label", "prob_low_vol", "prob_high_vol", "trend_allocation", "reversion_allocation")
    failure_conditions = "Sudden exogenous gap shocks before transition probabilities update; very short histories."
    capacity_notes = "Regime overlay on liquid benchmark futures/ETFs; high capacity."

    def _compute_raw(
        self,
        bars: pd.DataFrame,
        params: S09Parameters,
        optional_data: dict[str, Any] | None = None,
        position_mode: str = "LONG_ONLY",
    ) -> tuple[pd.DataFrame, dict[str, Any]]:
        opt = optional_data or {}
        # Build equal-weight market proxy series per date across universe without future peeking
        piv_close = bars.pivot_table(index="timestamp", columns="symbol", values="close").sort_index()
        mkt_rets = piv_close.pct_change(fill_method=None).mean(axis=1).fillna(0.0)
        dates = piv_close.index.to_list()
        n = len(dates)

        vol_s = mkt_rets.rolling(params.vol_window, min_periods=max(5, params.vol_window // 2)).std(ddof=1) * math.sqrt(252.0)
        skew_s = mkt_rets.rolling(params.skew_window, min_periods=max(10, params.skew_window // 2)).apply(
            lambda x: float(skew(x, bias=False)) if len(x) >= 5 and np.std(x) > 1e-12 else 0.0,
            raw=True,
        ).fillna(0.0)

        vix_df = opt.get("india_vix")
        has_vix = False
        if isinstance(vix_df, pd.DataFrame) and not vix_df.empty and {"timestamp", "close"}.issubset(vix_df.columns):
            vix_ts = pd.to_datetime(vix_df["timestamp"])
            vix_ts = vix_ts.dt.tz_localize("Asia/Kolkata") if vix_ts.dt.tz is None else vix_ts.dt.tz_convert("Asia/Kolkata")
            vix_aligned = pd.Series(vix_df["close"].astype(float).values, index=vix_ts).reindex(piv_close.index).ffill()
            has_vix = bool(vix_aligned.notna().all())
            feat_mat = np.column_stack([vol_s.to_numpy(dtype=float), skew_s.to_numpy(dtype=float), vix_aligned.to_numpy(dtype=float)])
        else:
            feat_mat = np.column_stack([vol_s.to_numpy(dtype=float), skew_s.to_numpy(dtype=float)])

        regime_rows: list[dict[str, Any]] = []
        last_fit = -999
        scaler: StandardScaler | None = None
        hmm_model: GaussianHMM | None = None
        state_order: np.ndarray | None = None
        last_transition: list[list[float]] = []

        for t in range(n):
            row_feat = feat_mat[t]
            if not np.all(np.isfinite(row_feat)):
                regime_rows.append({
                    "timestamp": dates[t],
                    "regime_label": None,
                    "prob_low_vol": None,
                    "prob_high_vol": None,
                    "trend_weight": np.nan,
                    "reversion_weight": np.nan,
                    "reason": "warmup_insufficient_obs",
                })
                continue

            if params.mode == "rule":
                hist_vols = feat_mat[: t + 1, 0]
                hist_vols = hist_vols[np.isfinite(hist_vols)]
                if len(hist_vols) < params.min_train_bars:
                    regime_rows.append({
                        "timestamp": dates[t],
                        "regime_label": None,
                        "prob_low_vol": None,
                        "prob_high_vol": None,
                        "trend_weight": np.nan,
                        "reversion_weight": np.nan,
                        "reason": "warmup_min_train_bars",
                    })
                    continue
                q70 = float(np.quantile(hist_vols, 0.70))
                is_high = row_feat[0] >= q70
                p_high = 1.0 if is_high else 0.0
                p_low = 1.0 - p_high
                tw = params.high_vol_trend_weight if is_high else params.low_vol_trend_weight
                regime_rows.append({
                    "timestamp": dates[t],
                    "regime_label": "HIGH_VOL" if is_high else "LOW_VOL",
                    "prob_low_vol": p_low,
                    "prob_high_vol": p_high,
                    "trend_weight": float(tw),
                    "reversion_weight": float(1.0 - tw),
                    "reason": "rule_vol_threshold",
                })
                continue

            # Expanding chronological fit strictly on prefix feat_mat[:t+1]
            valid_mask = np.all(np.isfinite(feat_mat[: t + 1]), axis=1)
            train_X = feat_mat[: t + 1][valid_mask]
            if len(train_X) < params.min_train_bars:
                regime_rows.append({
                    "timestamp": dates[t],
                    "regime_label": None,
                    "prob_low_vol": None,
                    "prob_high_vol": None,
                    "trend_weight": np.nan,
                    "reversion_weight": np.nan,
                    "reason": "warmup_min_train_bars",
                })
                continue

            if hmm_model is None or (t - last_fit) >= params.refit_every:
                last_fit = t
                scaler = StandardScaler()
                X_scaled = scaler.fit_transform(train_X)
                model = GaussianHMM(
                    n_components=params.n_states,
                    covariance_type="diag",
                    min_covar=1e-4,
                    n_iter=60,
                    tol=1e-3,
                    random_state=params.seed,
                )
                model.fit(X_scaled)
                # Ensure stochastic rows when an EM state has zero outgoing transitions on short windows
                row_sums = model.transmat_.sum(axis=1, keepdims=True)
                model.transmat_ = np.where(
                    row_sums > 1e-12,
                    model.transmat_ / np.maximum(row_sums, 1e-12),
                    1.0 / params.n_states,
                )
                sp_sum = float(np.sum(model.startprob_))
                model.startprob_ = (
                    model.startprob_ / sp_sum
                    if sp_sum > 1e-12
                    else np.full(params.n_states, 1.0 / params.n_states)
                )
                # Label states deterministically by training realized-volatility mean (column 0 of train_X)
                tr_states = model.predict(X_scaled)
                state_vols = [
                    float(np.mean(train_X[tr_states == s, 0])) if np.any(tr_states == s) else float(model.means_[s, 0])
                    for s in range(params.n_states)
                ]
                state_order = np.argsort(state_vols)
                hmm_model = model
                ord_idx = state_order
                tmat = model.transmat_[np.ix_(ord_idx, ord_idx)]
                last_transition = [[round(float(v), 4) for v in row] for row in tmat]

            assert scaler is not None and hmm_model is not None and state_order is not None
            prefix_scaled = scaler.transform(train_X)
            # Strictly forward-filtered probabilities at end of available prefix <= t
            raw_probs = _forward_filter_last(hmm_model, prefix_scaled)
            ordered_probs = np.array([raw_probs[s] for s in state_order], dtype=float)
            p_low = float(ordered_probs[0])
            p_high = float(ordered_probs[-1])
            state_weights = np.linspace(params.low_vol_trend_weight, params.high_vol_trend_weight, params.n_states)
            tw = float(np.dot(ordered_probs, state_weights))
            top_state = int(np.argmax(ordered_probs))
            label = "LOW_VOL" if top_state == 0 else ("HIGH_VOL" if top_state == params.n_states - 1 else "MID_VOL")

            regime_rows.append({
                "timestamp": dates[t],
                "regime_label": label,
                "prob_low_vol": clean_optional_float(p_low),
                "prob_high_vol": clean_optional_float(p_high),
                "trend_weight": float(tw),
                "reversion_weight": float(1.0 - tw),
                "reason": "hmm_forward_filter",
            })

        reg_df = pd.DataFrame(regime_rows)
        # Map scalar overlay signal (trend allocation tilt normalized to [-1, +1] via 2*trend_weight - 1, or trend_weight)
        out = bars[["timestamp", "symbol", "instrument_id", "available_at"]].merge(reg_df, on="timestamp", how="left")
        out["raw_score"] = np.where(out["trend_weight"].notna(), out["trend_weight"], np.nan)
        out["eligible"] = out["trend_weight"].notna()
        out["reason_codes"] = [
            [str(lbl or rsn)]
            for lbl, rsn in zip(out["regime_label"].tolist(), out["reason"].tolist())
        ]
        diagnostics = {
            "mode": params.mode,
            "n_states": params.n_states,
            "uses_india_vix": has_vix,
            "variant_note": "full_with_vix" if has_vix else "reduced_feature_without_india_vix",
            "transition_matrix": last_transition,
            "regime_series": [
                {
                    "timestamp": str(r["timestamp"]),
                    "regime_label": r["regime_label"],
                    "prob_low_vol": r["prob_low_vol"],
                    "prob_high_vol": r["prob_high_vol"],
                    "trend_weight": clean_optional_float(r["trend_weight"]),
                    "reversion_weight": clean_optional_float(r["reversion_weight"]),
                }
                for r in regime_rows
            ],
        }
        return out, diagnostics
