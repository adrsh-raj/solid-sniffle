from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd
from fastapi.testclient import TestClient

from workstation import data
from workstation.api import app
from workstation.research_lab.combine import (
    COMBINE_METHODS,
    combine_signals_walk_forward,
)
from workstation.research_lab.diagnostics import (
    compute_signal_diagnostics,
    orthogonalise_signal,
)
from workstation.research_lab.signals import (
    apply_signal_pipeline,
    build_signal_frame,
    compute_forward_returns,
)


def _make_panel(seed: int = 101, n_dates: int = 75, n_syms: int = 8) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, str]]:
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2025-01-01", periods=n_dates, tz="Asia/Kolkata")
    symbols = [f"SYM{i}" for i in range(n_syms)]
    sectors = {s: ("Banks" if i < n_syms // 2 else "IT") for i, s in enumerate(symbols)}

    bar_rows: list[dict] = []
    sig_rows: list[dict] = []
    prices = np.full(n_syms, 100.0)
    # Plant true next-session predictive alpha from score[t] into bar[t+1] open->close move
    true_alpha = np.zeros((n_dates, n_syms))
    for t in range(n_dates):
        score_t = rng.normal(0.0, 1.0, n_syms)
        true_alpha[t] = score_t
        for i, sym in enumerate(symbols):
            prev_close = prices[i]
            gap = float(np.exp(rng.normal(0.0, 0.002)))
            open_px = prev_close * gap
            # Day t return responds strongly to t-1 planted score + tiny noise
            signal_boost = 0.015 * true_alpha[t - 1, i] if t >= 1 else 0.0
            ret_intraday = signal_boost + rng.normal(0.0, 0.004)
            close_px = max(1.0, open_px * math_exp(ret_intraday))
            high_px = max(open_px, close_px) * 1.005
            low_px = min(open_px, close_px) * 0.995
            prices[i] = close_px
            bar_rows.append({
                "timestamp": dates[t],
                "symbol": sym,
                "open": round(open_px, 4),
                "high": round(high_px, 4),
                "low": round(low_px, 4),
                "close": round(close_px, 4),
                "volume": 50000.0,
            })
            sig_rows.append({
                "timestamp": dates[t],
                "symbol": sym,
                "raw_score": float(score_t[i]),
            })
    bars_df = pd.DataFrame(bar_rows)
    sig_df = build_signal_frame(pd.DataFrame(sig_rows), strategy_id="PLANTED", sector_map=sectors)
    return bars_df, sig_df, sectors


def math_exp(x: float) -> float:
    return float(np.exp(x))


class P3ResearchLabTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_root = data.ROOT
        data.ROOT = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(setattr, data, "ROOT", self.orig_root)

    def test_forward_returns_execution_alignment_and_numerical_fixture(self):
        # Verify forward returns align strictly from bar[t+1] open (NOT bar[t] close!)
        bars = pd.DataFrame({
            "timestamp": pd.bdate_range("2026-01-01", periods=5, tz="Asia/Kolkata"),
            "symbol": ["A"] * 5,
            "open": [10.0, 20.0, 22.0, 25.0, 30.0],
            "high": [12.0, 23.0, 25.0, 28.0, 31.0],
            "low": [9.0, 19.0, 21.0, 24.0, 29.0],
            "close": [100.0, 22.0, 24.0, 26.0, 30.0],  # Notice bar 0 close=100 != bar 1 open=20!
            "volume": [1000.0] * 5,
        })
        fwd = compute_forward_returns(bars, horizons=(1, 2), basis="next_open_to_close")
        # At bar 0: signal at bar 0 close fills at bar 1 open = 20.0; 1d exit at bar 1 close = 22.0 => +10%
        self.assertAlmostEqual(fwd.loc[0, "fwd_ret_1d"], (22.0 / 20.0) - 1.0, places=6)
        # 2d exit at bar 2 close = 24.0 from entry open = 20.0 => +20%
        self.assertAlmostEqual(fwd.loc[0, "fwd_ret_2d"], (24.0 / 20.0) - 1.0, places=6)

        # Deterministic quantile spread & turnover fixture across 4 symbols x 3 dates
        dates = pd.bdate_range("2026-01-01", periods=5, tz="Asia/Kolkata")
        rows = []
        sig_rows = []
        scores_by_sym = {"S1": -2.0, "S2": -1.0, "S3": 1.0, "S4": 2.0}
        ret_by_sym = {"S1": -0.02, "S2": -0.01, "S3": 0.01, "S4": 0.04}
        for sym, r in ret_by_sym.items():
            px = 100.0
            for t, dt in enumerate(dates):
                op = px
                cl = op * (1.0 + r)
                px = cl
                rows.append({"timestamp": dt, "symbol": sym, "open": op, "high": max(op, cl), "low": min(op, cl), "close": cl, "volume": 1000.0})
                sig_rows.append({"timestamp": dt, "symbol": sym, "raw_score": scores_by_sym[sym]})
        sf = build_signal_frame(pd.DataFrame(sig_rows), strategy_id="FIX")
        diag = compute_signal_diagnostics(sf, pd.DataFrame(rows), horizons=(1,), n_quantiles=2, assumed_cost_bps=10.0)
        self.assertAlmostEqual(diag["horizons"]["1"]["mean_ic"], 1.0, places=6)
        q = diag["horizons"]["1"]["quantiles"]
        # Top bucket mean = mean(0.01, 0.04) = 0.025, bottom = mean(-0.02, -0.01) = -0.015 => spread = 0.04
        self.assertAlmostEqual(q["gross_spread"], 0.04, places=6)
        # 5 bars with h=1 yields 4 valid periods: period 0 turnover=1.0, periods 1..3 turnover=0.0 => mean_turnover = 0.25
        self.assertAlmostEqual(q["mean_turnover"], 0.25, places=6)
        self.assertGreater(q["breakeven_cost_bps"], 500.0)

    def test_planted_positive_inverted_constant_missing_and_prefix_invariance(self):
        bars, sf, _ = _make_panel(seed=202, n_dates=60, n_syms=8)
        pos_diag = compute_signal_diagnostics(sf, bars, horizons=(1, 2, 5))
        self.assertEqual(pos_diag["mode"], "cross_sectional")
        self.assertGreater(pos_diag["horizons"]["1"]["mean_ic"], 0.5)
        self.assertGreater(pos_diag["horizons"]["1"]["hac_t_stat"], 5.0)
        self.assertGreater(pos_diag["horizons"]["1"]["quantiles"]["monotonicity"], 0.8)
        self.assertIsNotNone(pos_diag["fundamental_law"]["effective_independent_breadth"])

        # Inverted signal MUST produce exact negated IC
        inv_sf = sf.copy()
        inv_sf["raw_score"] = -inv_sf["raw_score"]
        inv_sf["normalised_score"] = -inv_sf["normalised_score"]
        inv_diag = compute_signal_diagnostics(inv_sf, bars, horizons=(1, 2, 5))
        self.assertAlmostEqual(
            inv_diag["horizons"]["1"]["mean_ic"], -pos_diag["horizons"]["1"]["mean_ic"], places=6
        )

        # Constant signal MUST return undefined IC with explicit reason (never 0.0!)
        const_sf = sf.copy()
        const_sf["normalised_score"] = 1.0
        const_diag = compute_signal_diagnostics(const_sf, bars, horizons=(1,))
        self.assertIsNone(const_diag["horizons"]["1"]["mean_ic"])
        self.assertEqual(const_diag["horizons"]["1"]["undefined_reason"], "constant_signal_zero_variance")

        # Missing scores NEVER silently replaced by 0
        miss_df = sf[["timestamp", "symbol", "raw_score"]].copy()
        miss_df.loc[0, "raw_score"] = np.nan
        rebuilt = build_signal_frame(miss_df, strategy_id="MISS")
        self.assertTrue(pd.isna(rebuilt.loc[0, "normalised_score"]))
        self.assertFalse(bool(rebuilt.loc[0, "eligible"]))
        self.assertIn("missing_score", rebuilt.loc[0, "reason_codes"])

        # Prefix invariance across causal normalization pipeline
        dates = sorted(sf["timestamp"].unique())
        cutoff = dates[30]
        base_pipe = apply_signal_pipeline(sf, ["winsorise", "sector_neutralise", "rank_normalise", "z_score"])
        mutated_sf = sf.copy()
        mutated_sf.loc[mutated_sf["timestamp"] > cutoff, "normalised_score"] *= 100.0
        mut_pipe = apply_signal_pipeline(mutated_sf, ["winsorise", "sector_neutralise", "rank_normalise", "z_score"])
        pd.testing.assert_series_equal(
            base_pipe.loc[base_pipe["timestamp"] <= cutoff, "normalised_score"],
            mut_pipe.loc[mut_pipe["timestamp"] <= cutoff, "normalised_score"],
        )

    def test_single_instrument_time_series_diagnostics(self):
        bars, sf, _ = _make_panel(seed=77, n_dates=60, n_syms=1)
        diag = compute_signal_diagnostics(sf, bars, horizons=(1, 5))
        self.assertEqual(diag["mode"], "time_series")
        self.assertIsNone(diag["cross_sectional_ic"]["value"])
        self.assertEqual(diag["cross_sectional_ic"]["undefined_reason"], "single_instrument_use_time_series_diagnostics")
        self.assertGreater(diag["horizons"]["1"]["ts_spearman_corr"], 0.4)
        self.assertGreater(diag["horizons"]["1"]["hac_t_stat"], 3.0)
        self.assertGreater(diag["horizons"]["1"]["hit_rate"], 0.6)

        # Prefix invariance on single-instrument expanding transforms
        dates = sorted(sf["timestamp"].unique())
        cutoff = dates[25]
        base_ts = apply_signal_pipeline(sf, ["winsorise", "z_score", "rank_normalise"])
        mut_sf = sf.copy()
        mut_sf.loc[mut_sf["timestamp"] > cutoff, "normalised_score"] = 9999.0
        mut_ts = apply_signal_pipeline(mut_sf, ["winsorise", "z_score", "rank_normalise"])
        pd.testing.assert_series_equal(
            base_ts.loc[base_ts["timestamp"] <= cutoff, "normalised_score"],
            mut_ts.loc[mut_ts["timestamp"] <= cutoff, "normalised_score"],
        )

    def test_orthogonalisation_and_chronological_signal_combination(self):
        bars, sf_alpha, sectors = _make_panel(seed=303, n_dates=70, n_syms=8)
        rng = np.random.default_rng(999)
        noise_df = build_signal_frame(
            sf_alpha[["timestamp", "symbol"]].assign(raw_score=rng.normal(0.0, 1.0, len(sf_alpha))),
            strategy_id="NOISE",
            sector_map=sectors,
        )
        # Clone factor highly correlated with alpha
        clone_df = build_signal_frame(
            sf_alpha[["timestamp", "symbol"]].assign(
                raw_score=0.9 * sf_alpha["raw_score"] + rng.normal(0.0, 0.1, len(sf_alpha))
            ),
            strategy_id="CLONE",
            sector_map=sectors,
        )

        # Orthogonalising alpha against clone should dramatically reduce residual IC vs raw IC
        ortho_clone = orthogonalise_signal(sf_alpha, {"clone": clone_df}, bars, horizon=1, min_train_obs=16)
        self.assertGreater(ortho_clone["mean_factor_r2"], 0.7)
        self.assertGreater(abs(ortho_clone["raw_ic"]), abs(ortho_clone["residual_ic"]))
        self.assertIn("clone", ortho_clone["correlation_matrix"]["target"])

        # Orthogonalising against unrelated noise retains positive residual IC
        ortho_noise = orthogonalise_signal(sf_alpha, {"noise": noise_df}, bars, horizon=1, min_train_obs=16)
        self.assertGreater(ortho_noise["residual_ic"], 0.5)

        # Walk-forward combination across ALL 7 methods + future leakage prefix check
        sigs = {"alpha": sf_alpha, "noise": noise_df}
        for method in COMBINE_METHODS:
            res = combine_signals_walk_forward(sigs, bars, method=method, horizon=1, min_train_dates=15, refit_every=5)
            self.assertEqual(res["method"], method)
            self.assertEqual(res["oos_diagnostics"]["mode"], "cross_sectional")
            self.assertIsNotNone(res["oos_diagnostics"]["horizons"]["1"]["mean_ic"])

        # Prefix invariance of GBM stacker under mutated future bars & scores
        dates = sorted(sf_alpha["timestamp"].unique())
        cut = dates[45]
        base_gbm = combine_signals_walk_forward(sigs, bars, method="gbm", horizon=2, min_train_dates=15, refit_every=5)["combined_signal"]
        fut_bars = bars.copy()
        fut_bars.loc[fut_bars["timestamp"] > cut, ["open", "high", "low", "close"]] *= 5.0
        fut_alpha = sf_alpha.copy()
        fut_alpha.loc[fut_alpha["timestamp"] > cut, "normalised_score"] *= -10.0
        fut_gbm = combine_signals_walk_forward(
            {"alpha": fut_alpha, "noise": noise_df}, fut_bars, method="gbm", horizon=2, min_train_dates=15, refit_every=5
        )["combined_signal"]
        # Up to cut - 2 (strictly before label overlap crosses cut), predictions MUST be identical!
        safe_dt = dates[40]
        pd.testing.assert_series_equal(
            base_gbm.loc[base_gbm["timestamp"] <= safe_dt, "normalised_score"],
            fut_gbm.loc[fut_gbm["timestamp"] <= safe_dt, "normalised_score"],
        )

    def test_p3_api_endpoints(self):
        with TestClient(app) as client:
            syn = client.post("/api/datasets/synthetic", json={"seed": 42, "periods": 90, "mode": "planted_trend"}).json()
            diag = client.post(
                "/api/research/diagnostics",
                json={
                    "dataset": syn["id"],
                    "strategy": "MA crossover",
                    "params": {"fast": 5, "slow": 15},
                    "preprocessing": ["winsorise", "sector_neutralise", "z_score"],
                },
            )
            self.assertEqual(diag.status_code, 200, diag.text)
            body = diag.json()
            self.assertEqual(body["diagnostics"]["mode"], "cross_sectional")
            self.assertIn("5", body["diagnostics"]["horizons"])

            ortho = client.post(
                "/api/research/orthogonalise",
                json={
                    "dataset": syn["id"],
                    "target_strategy": "MA crossover",
                    "factor_strategies": ["cross_sectional_momentum", "trailing_volatility"],
                    "horizon": 5,
                },
            )
            self.assertEqual(ortho.status_code, 200, ortho.text)
            self.assertIn("correlation_matrix", ortho.json())

            comb = client.post(
                "/api/research/combine",
                json={
                    "dataset": syn["id"],
                    "strategies": ["MA crossover", "Channel breakout"],
                    "method": "pca",
                    "horizon": 5,
                    "min_train_dates": 20,
                },
            )
            self.assertEqual(comb.status_code, 200, comb.text)
            self.assertEqual(comb.json()["method"], "pca")
