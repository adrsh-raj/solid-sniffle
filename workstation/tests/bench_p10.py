"""Genuine hardware-stamped performance benchmarks for Phase P10."""
from __future__ import annotations

import platform
import resource
import time

from workstation.comparison import compare_runs
from workstation.data_layer.synthetic import generate_synthetic_dataset
from workstation.engine.replay import run
from workstation.portfolio import build_factor_risk_model
from workstation.strategies.ma import Parameters


def _bench_backtest(n_syms: int, periods: int, seed: int) -> tuple[float, int]:
    syms = [f"SYM_{i:03d}" for i in range(n_syms)]
    t0 = time.perf_counter()
    syn = generate_synthetic_dataset(seed=seed, periods=periods, symbols=syms, mode="planted_trend")
    t_gen = time.perf_counter() - t0

    t1 = time.perf_counter()
    df = syn["frame"]
    p = Parameters(fast=5, slow=20)
    run_outputs = []
    for _, part in df.groupby("symbol", sort=False):
        res = run(part.reset_index(drop=True), p, 100000.0 / max(n_syms, 1), "vectorised", False, "MA crossover", cost_model="india_delivery")
        run_outputs.append(res)
    dt = time.perf_counter() - t1
    print(f"BENCH backtest symbols={n_syms:3d} periods={periods:3d} bars={len(df):5d} | gen={t_gen:.3f}s run={dt:.3f}s")
    return dt, len(run_outputs)


def main() -> None:
    print(f"Hardware: {platform.machine()} | CPU cores={__import__('os').cpu_count()} | Python={platform.python_version()}")
    _bench_backtest(1, 252, 10)
    _bench_backtest(50, 120, 20)
    _bench_backtest(200, 120, 30)
    _bench_backtest(500, 120, 40)

    # Parameter search (25 combinations on single symbol)
    syn_1 = generate_synthetic_dataset(seed=50, periods=252, symbols=["SYM_000"], mode="planted_trend")
    t_ps0 = time.perf_counter()
    runs_cmp = []
    for f in range(3, 8):
        for s in range(15, 25, 2):
            r = run(syn_1["frame"], Parameters(fast=f, slow=s), 100000.0, "vectorised", False, "MA crossover")
            r["id"] = f"p_{f}_{s}"
            r["config"] = {"cost_model": "zero"}
            runs_cmp.append(r)
    t_ps = time.perf_counter() - t_ps0
    print(f"BENCH param_search combinations=25 bars=252 | elapsed={t_ps:.3f}s")

    # Multi-strategy comparison (5 runs)
    t_cmp0 = time.perf_counter()
    compare_runs(runs_cmp[:5])
    print(f"BENCH multi_strategy_compare runs=5 bars=252 | elapsed={time.perf_counter() - t_cmp0:.3f}s")

    # Factor covariance model (200 symbols x 60 bars)
    syn_200 = generate_synthetic_dataset(seed=60, periods=65, symbols=[f"F_{i:03d}" for i in range(200)], mode="planted_trend")
    t_fc0 = time.perf_counter()
    build_factor_risk_model(syn_200["frame"], lookback_days=45)
    print(f"BENCH factor_risk_covariance symbols=200 dates=65 | elapsed={time.perf_counter() - t_fc0:.3f}s")

    rss_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0
    print(f"Peak process RSS: {rss_mb:.2f} MB")


if __name__ == "__main__":
    main()
