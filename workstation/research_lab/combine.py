"""Chronological walk-forward signal combination (equal, IC, ICIR, shrinkage, PCA, ridge, GBM)."""
from __future__ import annotations

import math
from typing import Any, Literal

import numpy as np
import pandas as pd
from scipy.stats import spearmanr
from sklearn.decomposition import PCA
from sklearn.ensemble import GradientBoostingRegressor
from sklearn.linear_model import Ridge
from sklearn.preprocessing import StandardScaler

from .diagnostics import compute_signal_diagnostics
from .signals import (
    ForwardReturnBasis,
    build_signal_frame,
    clean_float,
    compute_forward_returns,
)

CombineMethod = Literal["equal", "ic_weighted", "icir_weighted", "shrinkage", "pca", "ridge", "gbm"]
COMBINE_METHODS: tuple[CombineMethod, ...] = (
    "equal",
    "ic_weighted",
    "icir_weighted",
    "shrinkage",
    "pca",
    "ridge",
    "gbm",
)


def _date_ic_vector(panel: pd.DataFrame, signal_cols: list[str], ret_col: str) -> pd.DataFrame:
    rows: list[dict[str, Any]] = []
    for dt, grp in panel.groupby("timestamp", sort=True):
        entry: dict[str, Any] = {"timestamp": dt}
        for col in signal_cols:
            sub = grp[[col, ret_col]].dropna()
            if len(sub) >= 3 and float(sub[col].std()) > 1e-12 and float(sub[ret_col].std()) > 1e-12:
                rho = spearmanr(sub[col], sub[ret_col]).statistic
                entry[col] = float(rho) if rho is not None and math.isfinite(float(rho)) else 0.0
            else:
                entry[col] = np.nan
        rows.append(entry)
    return pd.DataFrame(rows).sort_values("timestamp").reset_index(drop=True)


def combine_signals_walk_forward(
    signals: dict[str, pd.DataFrame],
    bars: pd.DataFrame,
    *,
    method: CombineMethod = "ic_weighted",
    horizon: int = 5,
    min_train_dates: int = 25,
    refit_every: int = 10,
    forward_return_basis: ForwardReturnBasis = "next_open_to_close",
    seed: int = 42,
) -> dict[str, Any]:
    """Combine multiple signals chronologically with zero future information in weights/PCA/models.

    Training observations at any test date d strictly stop at matured dates `<= d - horizon - 1`
    so target forward returns never overlap into test evaluation.
    """
    if method not in COMBINE_METHODS:
        raise ValueError(f"Unknown combination method: {method}")
    names = sorted(signals)
    if len(names) < 2:
        raise ValueError("Provide at least 2 distinct signals to combine")

    fwd = compute_forward_returns(bars, horizons=(horizon,), basis=forward_return_basis)
    ret_col = f"fwd_ret_{horizon}d"

    panel: pd.DataFrame | None = None
    for idx, name in enumerate(names):
        df = signals[name][["timestamp", "symbol", "normalised_score"]].copy()
        ts = pd.to_datetime(df["timestamp"], errors="raise")
        df["timestamp"] = ts.dt.tz_localize("Asia/Kolkata") if ts.dt.tz is None else ts.dt.tz_convert("Asia/Kolkata")
        df = df.rename(columns={"normalised_score": name})
        panel = df if idx == 0 else panel.merge(df, on=["timestamp", "symbol"], how="inner")

    assert panel is not None
    panel = panel.merge(fwd[["timestamp", "symbol", ret_col]], on=["timestamp", "symbol"], how="left")
    panel = panel.sort_values(["timestamp", "symbol"]).reset_index(drop=True)

    # Cross-sectional rank-z normalization at date t uses only date-t available features
    feat_cols = [f"__z_{n}" for n in names]
    for name, zcol in zip(names, feat_cols):
        def _z(s: pd.Series) -> pd.Series:
            sd = float(s.std(ddof=1))
            if not math.isfinite(sd) or sd <= 1e-12:
                return pd.Series(np.nan, index=s.index)
            return (s - float(s.mean())) / sd

        panel[zcol] = panel.groupby("timestamp", group_keys=False)[name].apply(_z)

    unique_dates = sorted(panel["timestamp"].unique())
    ic_hist = _date_ic_vector(panel, names, ret_col)
    purge_gap = horizon + 1

    combined_scores = pd.Series(np.nan, index=panel.index, dtype=float)
    weight_history: list[dict[str, Any]] = []

    current_model: Any = None
    current_weights = np.full(len(names), 1.0 / len(names))
    last_fit_idx = -999

    for d_idx, dt in enumerate(unique_dates):
        cur_rows = panel[panel["timestamp"] == dt]
        train_cutoff_idx = d_idx - purge_gap
        if train_cutoff_idx + 1 < min_train_dates and method != "equal":
            continue

        if method == "equal":
            current_weights = np.full(len(names), 1.0 / len(names))
        elif d_idx - last_fit_idx >= refit_every or current_model is None:
            last_fit_idx = d_idx
            matured_dates = set(unique_dates[: train_cutoff_idx + 1])
            tr_df = panel[panel["timestamp"].isin(matured_dates)][[*feat_cols, ret_col]].dropna()
            ic_tr = ic_hist[ic_hist["timestamp"].isin(matured_dates)][names]

            if method == "ic_weighted":
                raw_w = np.nan_to_num(ic_tr.mean().to_numpy(dtype=float), nan=0.0)
                denom = float(np.sum(np.abs(raw_w)))
                current_weights = (raw_w / denom) if denom > 1e-12 else np.full(len(names), 1.0 / len(names))
            elif method == "icir_weighted":
                mu = np.nan_to_num(ic_tr.mean().to_numpy(dtype=float), nan=0.0)
                sd = np.nan_to_num(ic_tr.std(ddof=1).to_numpy(dtype=float), nan=1.0)
                sd = np.where(sd > 1e-9, sd, 1.0)
                raw_w = mu / sd
                denom = float(np.sum(np.abs(raw_w)))
                current_weights = (raw_w / denom) if denom > 1e-12 else np.full(len(names), 1.0 / len(names))
            elif method == "shrinkage":
                mu = np.nan_to_num(ic_tr.mean().to_numpy(dtype=float), nan=0.0)
                eq = np.full(len(names), float(np.mean(mu))) if len(mu) else np.zeros(len(names))
                shrunk = 0.5 * mu + 0.5 * eq
                denom = float(np.sum(np.abs(shrunk)))
                current_weights = (shrunk / denom) if denom > 1e-12 else np.full(len(names), 1.0 / len(names))
            elif method == "pca":
                if len(tr_df) >= 10:
                    scaler = StandardScaler()
                    X_tr = scaler.fit_transform(tr_df[feat_cols].to_numpy(dtype=float))
                    pca = PCA(n_components=1, random_state=seed)
                    pc1 = pca.fit_transform(X_tr).ravel()
                    # Orient PC1 direction using matured training returns ONLY
                    y_tr = tr_df[ret_col].to_numpy(dtype=float)
                    sign = 1.0 if float(np.cov(pc1, y_tr)[0, 1]) >= 0 else -1.0
                    current_model = ("pca", scaler, pca, sign)
            elif method == "ridge":
                if len(tr_df) >= 10:
                    scaler = StandardScaler()
                    X_tr = scaler.fit_transform(tr_df[feat_cols].to_numpy(dtype=float))
                    y_tr = tr_df[ret_col].to_numpy(dtype=float)
                    model = Ridge(alpha=10.0, random_state=seed)
                    model.fit(X_tr, y_tr)
                    current_model = ("sklearn", scaler, model)
            elif method == "gbm" and len(tr_df) >= 15:
                scaler = StandardScaler()
                X_tr = scaler.fit_transform(tr_df[feat_cols].to_numpy(dtype=float))
                y_tr = tr_df[ret_col].to_numpy(dtype=float)
                model = GradientBoostingRegressor(
                    n_estimators=25, max_depth=2, learning_rate=0.08, random_state=seed
                )
                model.fit(X_tr, y_tr)
                current_model = ("sklearn", scaler, model)

        valid_cur = cur_rows[feat_cols].dropna()
        if valid_cur.empty:
            continue
        X_cur = valid_cur.to_numpy(dtype=float)

        if method in ("equal", "ic_weighted", "icir_weighted", "shrinkage"):
            combined_scores.loc[valid_cur.index] = X_cur @ current_weights
            weight_history.append({
                "timestamp": str(dt),
                "weights": {n: clean_float(w) for n, w in zip(names, current_weights)},
            })
        elif current_model is not None:
            kind = current_model[0]
            if kind == "pca":
                _, scaler, pca, sign = current_model
                pred = sign * pca.transform(scaler.transform(X_cur)).ravel()
                loadings = sign * pca.components_[0]
                norm_sum = float(np.sum(np.abs(loadings))) or 1.0
                weight_history.append({
                    "timestamp": str(dt),
                    "weights": {n: clean_float(w / norm_sum) for n, w in zip(names, loadings)},
                })
            else:
                _, scaler, model = current_model
                pred = model.predict(scaler.transform(X_cur))
            combined_scores.loc[valid_cur.index] = pred

    out_frame = build_signal_frame(
        panel[["timestamp", "symbol"]].assign(raw_score=combined_scores),
        strategy_id=f"COMBINE_{method.upper()}",
        strategy_version="1.0",
        model_fit_id=f"wf_{method}_h{horizon}",
    )
    oos_diag = compute_signal_diagnostics(
        out_frame, bars, horizons=(1, 2, 5, 10, 20), forward_return_basis=forward_return_basis
    )
    return {
        "method": method,
        "horizon": horizon,
        "signals": names,
        "evaluated_dates": len(unique_dates),
        "weight_history": weight_history,
        "combined_signal": out_frame,
        "oos_diagnostics": oos_diag,
    }
