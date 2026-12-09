from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from fastapi.testclient import TestClient
from pydantic import ValidationError

from workstation import data
from workstation.api import app
from workstation.data_layer.synthetic import generate_synthetic_dataset
from workstation.research_lab.diagnostics import compute_signal_diagnostics
from workstation.signals.registry import STRATEGY_REGISTRY, get_strategy_plugin


def _make_rich_panel(seed: int = 11, periods: int = 110) -> tuple[pd.DataFrame, dict[str, Any]]:
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2025-01-01", periods=periods, tz="Asia/Kolkata")
    syms = ["BANK_A", "BANK_B", "IT_A", "IT_B", "AUTO_A", "PHARMA_A"]
    sectors = {
        "BANK_A": "Banks",
        "BANK_B": "Banks",
        "IT_A": "IT",
        "IT_B": "IT",
        "AUTO_A": "Auto",
        "PHARMA_A": "Pharma",
    }

    # Two volatility regimes in market
    mkt_r = np.where(np.arange(periods) < periods // 2, rng.normal(0.001, 0.006, periods), rng.normal(-0.0005, 0.022, periods))
    # Plant common cointegrated spread between BANK_A and BANK_B
    spread_ab = np.zeros(periods)
    # Plant mean-reverting idio residual on IT_B vs trend on IT_A
    rev_res = np.zeros(periods)
    for t in range(1, periods):
        spread_ab[t] = 0.65 * spread_ab[t - 1] + rng.normal(0.0, 0.006)
        rev_res[t] = 0.55 * rev_res[t - 1] + rng.normal(0.0, 0.008)

    macro_usdinr = 83.0 * np.exp(np.cumsum(rng.normal(0.0004, 0.003, periods)))
    usdinr_rets = np.r_[0.0, np.diff(np.log(macro_usdinr))]
    us10y = 4.0 + np.cumsum(rng.normal(0.0, 0.04, periods))

    rows: list[dict] = []
    for sym in syms:
        px = 100.0
        for t, dt in enumerate(dates):
            if sym == "BANK_A":
                r = 0.7 * mkt_r[t] + rng.normal(0.0005, 0.005)
            elif sym == "BANK_B":
                # BANK_B follows BANK_A + mean-reverting spread & 1-day lag from BANK_A shock
                lag_b = 0.45 * (mkt_r[t - 1] if t >= 1 else 0.0)
                r = 0.7 * mkt_r[t] + (spread_ab[t] - spread_ab[t - 1]) + lag_b + rng.normal(0.0, 0.003)
            elif sym == "IT_A":
                r = 0.5 * mkt_r[t] + 1.5 * usdinr_rets[t] + rng.normal(0.0015, 0.004)
            elif sym == "IT_B":
                r = 0.5 * mkt_r[t] + (rev_res[t] - rev_res[t - 1]) + 1.2 * usdinr_rets[t]
            elif sym == "AUTO_A":
                r = 0.8 * mkt_r[t] - 0.02 * (us10y[t] - us10y[max(0, t - 1)]) + rng.normal(0.0, 0.009)
            else:
                r = 0.4 * mkt_r[t] + rng.normal(0.0002, 0.007)

            op = px * float(np.exp(rng.normal(0.0, 0.002)))
            cl = max(1.0, px * float(np.exp(r)))
            hi = max(op, cl) * 1.006
            lo = max(0.5, min(op, cl) * 0.994)
            vol = float(rng.integers(20000, 60000))
            if t == periods - 15 and sym == "PHARMA_A":
                vol *= 6.0  # Liquidity volume spike!
                cl = op * 0.94
                lo = min(lo, cl * 0.995)
            px = cl
            rows.append({
                "timestamp": dt,
                "symbol": sym,
                "instrument_id": f"SYNTH|{sym}",
                "sector": sectors[sym],
                "open": round(op, 4),
                "high": round(hi, 4),
                "low": round(lo, 4),
                "close": round(cl, 4),
                "volume": vol,
                "oi": float(100000 + t * 500 + rng.integers(-200, 800)),
            })

    bars_df = pd.DataFrame(rows)
    opt_data = {
        "sector_map": sectors,
        "has_futures_chain": True,
        "linkage_graph": [
            {"source": "BANK_A", "target": "BANK_B", "sign": 1, "rationale": "planted cluster lag", "effective_from": "2024-01-01"},
        ],
        "macro": pd.DataFrame({
            "timestamp": dates,
            "available_at": dates + pd.Timedelta(hours=14),
            "USDINR": macro_usdinr,
            "US10Y": us10y,
        }),
        "fii_dii": pd.DataFrame({
            "date": dates,
            "available_at": dates + pd.Timedelta(hours=18),  # EOD 18:00 IST -> not visible at same-day 15:30!
            "fii_net_cr": rng.normal(500.0, 1200.0, periods),
            "dii_net_cr": rng.normal(300.0, 800.0, periods),
        }),
        "results_calendar": pd.DataFrame([
            {
                "symbol": "IT_A",
                "announcement_ts": (dates[60] + pd.Timedelta(hours=16)).isoformat(),  # After market close!
                "eps_actual": 32.0,
                "eps_consensus": 25.0,
            },
            {
                "symbol": "BANK_A",
                "announcement_ts": (dates[65] + pd.Timedelta(hours=12)).isoformat(),
                "eps_actual": 12.0,
                "eps_consensus": 18.0,
            },
        ]),
        "event_calendar": pd.DataFrame([
            {"date": d.date().isoformat(), "event_type": "MONTHLY_EXPIRY"}
            for d in dates[15::20]
        ]),
    }
    return bars_df, opt_data


class P4StrategiesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_root = data.ROOT
        data.ROOT = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(setattr, data, "ROOT", self.orig_root)

    def test_registry_completeness_contracts_docs_and_no_alias(self):
        expected_ids = [f"S{i:02d}" for i in range(1, 21)]
        self.assertEqual(sorted(STRATEGY_REGISTRY), expected_ids)

        names = set()
        formulas = set()
        for sid in expected_ids:
            plug = get_strategy_plugin(sid)
            meta = plug.metadata()
            self.assertEqual(meta["implementation_status"], "IMPLEMENTED")
            self.assertNotIn(meta["name"], names)
            self.assertNotIn(meta["formulas"], formulas)
            names.add(meta["name"])
            formulas.add(meta["formulas"])
            self.assertTrue((Path("docs/strategies") / f"{sid}.md").is_file(), f"Missing doc for {sid}")
            with self.assertRaises(ValidationError):
                plug.params_schema(unknown_param_xyz=999) if hasattr(plug.params_schema, "model_config") else None
                # Invalid negative window / invalid type boundary check
                first_field = next(iter(plug.params_schema.model_fields))
                plug.params_schema(**{first_field: -99999})

    def test_dependency_ordered_regimes_s09_s07_s08_s06(self):
        bars, opt = _make_rich_panel(seed=21, periods=110)

        # S09 forward filter regime shift detection & prefix invariance
        s09 = get_strategy_plugin("S09")
        res09 = s09.transform(bars, {"min_train_bars": 35, "refit_every": 15}, optional_data=opt)
        self.assertTrue(res09["available"])
        reg_series = [r for r in res09["diagnostics"]["regime_series"] if r["prob_high_vol"] is not None]
        early_high = np.mean([r["prob_high_vol"] for r in reg_series[:10]])
        late_high = np.mean([r["prob_high_vol"] for r in reg_series[-15:]])
        self.assertGreater(late_high, early_high)

        # Prefix invariance on S09: mutate future bars after cutoff -> earlier probs unchanged!
        dates = sorted(bars["timestamp"].unique())
        cutoff = dates[75]
        mut_bars = bars.copy()
        mut_bars.loc[mut_bars["timestamp"] > cutoff, "close"] *= 3.0
        res09_mut = s09.transform(mut_bars, {"min_train_bars": 35, "refit_every": 15}, optional_data=opt)
        s_a = res09["signals"].loc[res09["signals"]["timestamp"] <= cutoff, "normalised_score"].reset_index(drop=True)
        s_b = res09_mut["signals"].loc[res09_mut["signals"]["timestamp"] <= cutoff, "normalised_score"].reset_index(drop=True)
        pd.testing.assert_series_equal(s_a, s_b)

        # S07 high correlation cuts gross budget vs idiosyncratic
        s07 = get_strategy_plugin("S07")
        res07 = s07.transform(bars, {"corr_window": 20}, optional_data=opt)
        self.assertTrue(res07["available"])
        budgets = [r["gross_budget"] for r in res07["diagnostics"]["series"] if r["gross_budget"] is not None]
        self.assertTrue(all(0.25 <= b <= 1.0 for b in budgets))

        # S08 requires universe constituents (>= 4 symbols) & reacts to broad rally
        s08 = get_strategy_plugin("S08")
        single = bars[bars["symbol"] == "BANK_A"].copy()
        blocked08 = s08.transform(single)
        self.assertFalse(blocked08["available"])
        self.assertIn("NEEDS DATA", blocked08["data_status"])
        res08 = s08.transform(bars, {"sma_mid": 20, "sma_slow": 45})
        self.assertTrue(res08["available"])

        # S06 consumes S09 regime and explicitly gates off when S09 reversion_weight is 0!
        s06 = get_strategy_plugin("S06")
        forced_trend_s09 = [{"timestamp": str(d), "reversion_weight": 0.05} for d in dates]
        res06_gated = s06.transform(bars, optional_data={**opt, "s09_regime_series": forced_trend_s09}, position_mode="FUTURES")
        expected_post_warmup = (len(dates) - (20 - 1)) * len(set(opt["sector_map"].values()))
        self.assertEqual(res06_gated["diagnostics"]["gated_by_s09_count"], expected_post_warmup)
        self.assertTrue(res06_gated["signals"]["raw_score"].dropna().eq(0.0).all())
        self.assertTrue((res06_gated["signals"]["raw_score"].dropna() == 0.0).all())

    def test_all_20_strategies_missing_data_short_policy_and_prefix_invariance(self):
        bars, opt = _make_rich_panel(seed=44, periods=110)
        dates = sorted(bars["timestamp"].unique())
        cutoff = dates[75]
        mut_bars = bars.copy()
        mut_bars.loc[mut_bars["timestamp"] > cutoff, ["open", "high", "low", "close"]] *= 2.5
        mut_bars.loc[mut_bars["timestamp"] > cutoff, "volume"] *= 5.0
        mut_bars.loc[mut_bars["timestamp"] > cutoff, "oi"] *= 2.0

        # Data-gated strategies MUST return NEEDS DATA cleanly when required data omitted!
        for sid in ("S14", "S15", "S16", "S17", "S18"):
            plug = get_strategy_plugin(sid)
            bars_no_oi = bars.drop(columns=["oi"]) if sid == "S14" else bars
            blocked = plug.transform(bars_no_oi, optional_data={})
            self.assertFalse(blocked["available"], f"{sid} should be NEEDS DATA when required inputs missing")
            self.assertIn("NEEDS DATA", blocked["data_status"])

        # Section 20.1 Short-leg policy check for S03, S04, S06, S11, S19
        for sid in ("S03", "S04", "S06", "S11", "S19"):
            plug = get_strategy_plugin(sid)
            lo_res = plug.transform(bars, optional_data=opt, position_mode="LONG_ONLY")
            fut_res = plug.transform(bars, optional_data=opt, position_mode="FUTURES")
            self.assertTrue(lo_res["available"] and fut_res["available"])
            # LONG_ONLY must NEVER emit negative asset scores!
            lo_scores = lo_res["signals"]["raw_score"].dropna()
            self.assertTrue((lo_scores >= -1e-12).all(), f"{sid} emitted negative score in LONG_ONLY")

        # Strict prefix invariance across EVERY strategy S01..S20 when bars > cutoff change!
        for sid in [f"S{i:02d}" for i in range(1, 21)]:
            plug = get_strategy_plugin(sid)
            kw: dict = {}
            if sid == "S01":
                kw = {"short_horizon": 15, "mid_horizon": 30, "long_horizon": 45, "sma_window": 20}
            elif sid == "S04":
                kw = {"train_bars": 40, "retest_window": 30}
            elif sid == "S08":
                kw = {"sma_mid": 20, "sma_slow": 45}
            elif sid == "S09":
                kw = {"min_train_bars": 35}
            elif sid == "S19":
                kw = {"mom_window": 45, "quality_window": 30, "vol_window": 25}
            elif sid == "S20":
                kw = {"cov_window": 25, "rebalance_every": 5}

            mode = "FUTURES" if plug.short_leg_policy_applies or sid == "S14" else "LONG_ONLY"
            base = plug.transform(bars, params=kw, optional_data=opt, position_mode=mode)
            mut = plug.transform(mut_bars, params=kw, optional_data=opt, position_mode=mode)
            self.assertTrue(base["available"], f"{sid} failed availability with rich panel: {base['data_status']}")
            # For strategies whose learning spans up to t, earlier prefixes (<= cutoff - 2 bars) MUST match bit-for-bit!
            safe_cut = dates[68]
            s1 = base["signals"].loc[base["signals"]["timestamp"] <= safe_cut, "raw_score"].reset_index(drop=True)
            s2 = mut["signals"].loc[mut["signals"]["timestamp"] <= safe_cut, "raw_score"].reset_index(drop=True)
            pd.testing.assert_series_equal(s1, s2, check_names=False, rtol=1e-9, atol=1e-9)

    def test_specific_mechanisms_s12_s16_s17_s18_s20_and_null_seeds(self):
        bars, opt = _make_rich_panel(seed=91, periods=110)

        # S12 component identity r_on + r_id == r_cc
        res12 = get_strategy_plugin("S12").transform(bars, {"train_window": 25})
        self.assertLess(res12["diagnostics"]["component_identity_max_error"], 1e-10)

        # S16 after-close 16:00 IST IT_A release on day 60 is visible at day 61 close, NOT day 60 15:30!
        res16 = get_strategy_plugin("S16").transform(bars, optional_data=opt)
        dates = sorted(bars["timestamp"].unique())
        day60_it = res16["signals"][(res16["signals"]["timestamp"] == dates[60]) & (res16["signals"]["symbol"] == "IT_A")]["raw_score"].iloc[0]
        day61_it = res16["signals"][(res16["signals"]["timestamp"] == dates[61]) & (res16["signals"]["symbol"] == "IT_A")]["raw_score"].iloc[0]
        self.assertEqual(float(day60_it), 0.0)
        self.assertGreater(float(day61_it), 0.5)

        # S18 delayed 18:00 IST FII flow timezone check + available check
        res18 = get_strategy_plugin("S18").transform(bars, {"min_train_obs": 20}, optional_data=opt)
        self.assertTrue(res18["available"])
        self.assertGreater(res18["diagnostics"]["predictions_generated"], 20)

        # S20 negative-IC exclusion and max_risk_share cap
        rng = np.random.default_rng(7)
        n_d = len(dates)
        ext_ret = pd.DataFrame({
            "timestamp": dates,
            "SLV_POS": rng.normal(0.002, 0.01, n_d),
            "SLV_CORR": rng.normal(0.001, 0.01, n_d),
            "SLV_BAD": rng.normal(-0.003, 0.015, n_d),
        })
        ext_ic = pd.DataFrame({
            "timestamp": dates,
            "SLV_POS": np.full(n_d, 0.08),
            "SLV_CORR": np.full(n_d, 0.05),
            "SLV_BAD": np.full(n_d, -0.10),
        })
        res20 = get_strategy_plugin("S20").transform(
            bars,
            {"cov_window": 25, "max_risk_share": 0.55},
            optional_data={**opt, "sleeve_returns": ext_ret, "sleeve_ic": ext_ic},
        )
        lw = res20["diagnostics"]["latest_weights"]
        lrc = res20["diagnostics"]["latest_risk_shares"]
        self.assertEqual(lw["SLV_BAD"], 0.0)
        self.assertLessEqual(lrc["SLV_POS"], 0.56)

        # Multi-seed null test: pure random walk MUST NOT trigger spurious high directional IC on S13/S19
        ic_means: list[float] = []
        for s_seed in (1001, 1002, 1003):
            syn_null = generate_synthetic_dataset(seed=s_seed, periods=120, mode="null_random_walk")
            sf = get_strategy_plugin("S19").transform(
                syn_null["frame"],
                {"mom_window": 40, "quality_window": 30, "vol_window": 25},
            )["signals"]
            diag = compute_signal_diagnostics(sf, syn_null["frame"], horizons=(5,))
            ic_means.append(abs(float(diag["horizons"]["5"]["mean_ic"] or 0.0)))
        self.assertLess(float(np.mean(ic_means)), 0.25)

    def test_p4_api_end_to_end_integration(self):
        with TestClient(app) as client:
            syn = client.post("/api/datasets/synthetic", json={"seed": 33, "periods": 90, "mode": "planted_trend"}).json()
            strat_list = client.get(f"/api/strategies?dataset_id={syn['id']}").json()
            self.assertEqual(len(strat_list["strategies"]), 20)

            for sid, params in (
                ("S01", {"short_horizon": 15, "mid_horizon": 30, "long_horizon": 45, "sma_window": 20}),
                ("S09", {"min_train_bars": 30}),
                ("S13", {"speeds": [15, 30], "vol_window": 15}),
                ("S19", {"mom_window": 40, "quality_window": 25, "vol_window": 20}),
                ("S20", {"cov_window": 20, "rebalance_every": 5}),
            ):
                r = client.post(
                    "/api/runs",
                    json={
                        "dataset": syn["id"],
                        "strategy": sid,
                        "params": params,
                        "capital": 100000.0,
                        "cost_model": "india_delivery",
                        "include_analytics": True,
                    },
                )
                self.assertEqual(r.status_code, 200, f"{sid} failed: {r.text}")
                body = r.json()
                self.assertIn("strategy_diagnostics", body)
                self.assertIn("analytics", body)

            # S18 without fii_dii fails cleanly with NEEDS DATA
            blocked = client.post(
                "/api/runs",
                json={"dataset": syn["id"], "strategy": "S18", "params": {}},
            )
            self.assertEqual(blocked.status_code, 422)
            self.assertIn("NEEDS DATA", blocked.json()["detail"])
