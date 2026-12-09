"""Comprehensive performance, risk, trade analytics, and benchmark metrics with explicit formulas."""
from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd
from scipy.stats import kurtosis, skew


def _metric(
    value: float | None,
    *,
    unit: str,
    formula: str,
    sample_size: int,
    undefined_reason: str | None = None,
) -> dict[str, Any]:
    if value is not None and not math.isfinite(value):
        value = None
        undefined_reason = undefined_reason or "non_finite_result"
    return {
        "value": None if value is None else float(value),
        "unit": unit,
        "formula": formula,
        "sample_size": int(sample_size),
        "undefined_reason": undefined_reason,
    }


def extract_round_trip_trades(
    fills: list[dict[str, Any]],
    ledger: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Pair fills into round-trip trades and compute MAE/MFE against underlying bar ledger."""
    trades: list[dict[str, Any]] = []
    open_trades: dict[str, dict[str, Any]] = {}

    for fill in fills:
        qty = int(fill["quantity"])
        if qty <= 0:
            continue
        side = fill["side"]
        fill_bar = int(fill["fill_bar"])
        price = float(fill.get("execution_price", fill["price"]))
        cost = float(fill.get("total_cost", 0.0))
        sym = str(fill.get("symbol", "__default__"))

        open_trade = open_trades.get(sym)
        if open_trade is None:
            open_trades[sym] = {
                "trade_id": len(trades) + len(open_trades) + 1,
                "symbol": str(fill.get("symbol", "")),
                "direction": "LONG" if side == "BUY" else "SHORT",
                "entry_bar": fill_bar,
                "entry_time": fill["timestamp"],
                "entry_price": price,
                "quantity": qty,
                "entry_cost": cost,
            }
        else:
            exit_bar = fill_bar
            direction = open_trade["direction"]
            entry_px = open_trade["entry_price"]
            trade_qty = min(open_trade["quantity"], qty)
            if direction == "LONG":
                gross = (price - entry_px) * trade_qty
            else:
                gross = (entry_px - price) * trade_qty
            total_cost = open_trade["entry_cost"] + cost
            net = gross - total_cost

            # MAE / MFE over bars [entry_bar .. exit_bar]
            mae = 0.0
            mfe = 0.0
            if 0 <= open_trade["entry_bar"] <= exit_bar < len(ledger):
                window = ledger[open_trade["entry_bar"] : exit_bar + 1]
                if direction == "LONG":
                    min_low = min(float(b.get("low", b.get("close", entry_px))) for b in window)
                    max_high = max(float(b.get("high", b.get("close", entry_px))) for b in window)
                    mae = min(0.0, (min_low - entry_px) / entry_px)
                    mfe = max(0.0, (max_high - entry_px) / entry_px)
                else:
                    max_high = max(float(b.get("high", b.get("close", entry_px))) for b in window)
                    min_low = min(float(b.get("low", b.get("close", entry_px))) for b in window)
                    mae = min(0.0, (entry_px - max_high) / entry_px)
                    mfe = max(0.0, (entry_px - min_low) / entry_px)

            trades.append({
                "trade_id": open_trade["trade_id"],
                "symbol": open_trade["symbol"],
                "direction": direction,
                "entry_bar": open_trade["entry_bar"],
                "exit_bar": exit_bar,
                "entry_time": open_trade["entry_time"],
                "exit_time": fill["timestamp"],
                "holding_bars": max(1, exit_bar - open_trade["entry_bar"]),
                "quantity": trade_qty,
                "entry_price": entry_px,
                "exit_price": price,
                "gross_pnl": float(gross),
                "total_cost": float(total_cost),
                "net_pnl": float(net),
                "return_pct": float(net / (entry_px * trade_qty)) if entry_px * trade_qty > 0 else None,
                "mae_pct": float(mae),
                "mfe_pct": float(mfe),
            })
            open_trades.pop(sym, None)
    return trades


def compute_metrics(
    ledger: list[dict[str, Any]],
    fills: list[dict[str, Any]],
    capital: float,
    *,
    periods_per_year: int = 252,
    benchmark_returns: list[float] | None = None,
) -> dict[str, Any]:
    """Compute full Section 13 metrics dictionary (summary values + detailed metadata)."""
    if not ledger or capital <= 0:
        raise ValueError("Non-empty ledger and positive capital required")

    equities = np.array([float(r["equity"]) for r in ledger], dtype=float)
    timestamps = pd.to_datetime([r["timestamp"] for r in ledger])
    n_bars = len(equities)
    rets = np.diff(equities) / equities[:-1] if n_bars >= 2 else np.array([], dtype=float)
    n_rets = len(rets)

    final_equity = float(equities[-1])
    total_return = final_equity / capital - 1.0
    total_cost = sum(float(f.get("total_cost", 0.0)) for f in fills)
    total_slippage = sum(float(f.get("slippage_cost", 0.0)) for f in fills)
    net_pnl = final_equity - capital
    gross_pnl = net_pnl + total_cost

    # Drawdown & Ulcer Index
    drawdowns = np.array([float(r["drawdown"]) for r in ledger], dtype=float)
    max_dd = float(np.max(drawdowns))
    dd_duration = 0
    cur_dd = 0
    for d in drawdowns:
        if d > 1e-12:
            cur_dd += 1
            dd_duration = max(dd_duration, cur_dd)
        else:
            cur_dd = 0
    ulcer_index = float(np.sqrt(np.mean(np.square(drawdowns * 100.0)))) if n_bars > 0 else None

    # CAGR
    cagr = None
    cagr_reason = None
    if n_bars >= 2:
        years = max((timestamps[-1] - timestamps[0]).days / 365.25, n_rets / periods_per_year)
        if years > 0 and final_equity > 0:
            cagr = float((final_equity / capital) ** (1.0 / years) - 1.0)
        else:
            cagr_reason = "non_positive_duration_or_equity"
    else:
        cagr_reason = "insufficient_bars"

    # Volatility, Downside Deviation, Sharpe, Sortino, Calmar, Omega
    vol = dd_dev = sharpe = sortino = calmar = omega = None
    var_95 = cvar_95 = ret_skew = ret_kurt_raw = ret_kurt_excess = tail_ratio = None
    vol_reason = sharpe_reason = sortino_reason = calmar_reason = omega_reason = dist_reason = None

    if n_rets >= 2:
        std_r = float(np.std(rets, ddof=1))
        mean_r = float(np.mean(rets))
        vol = std_r * math.sqrt(periods_per_year)
        if std_r > 1e-12:
            sharpe = (mean_r / std_r) * math.sqrt(periods_per_year)
        else:
            sharpe_reason = "zero_return_variance"

        downside = np.minimum(rets, 0.0)
        dd_std = float(np.sqrt(np.mean(np.square(downside))))
        dd_dev = dd_std * math.sqrt(periods_per_year)
        if dd_std > 1e-12:
            sortino = (mean_r / dd_std) * math.sqrt(periods_per_year)
        else:
            sortino_reason = "zero_downside_deviation"

        gains = float(np.sum(np.maximum(rets, 0.0)))
        losses = float(np.sum(np.maximum(-rets, 0.0)))
        if losses > 1e-12:
            omega = gains / losses
        else:
            omega_reason = "zero_negative_returns"

        if cagr is not None and max_dd > 1e-12:
            calmar = cagr / max_dd
        else:
            calmar_reason = "zero_drawdown" if cagr is not None else cagr_reason

        sorted_rets = np.sort(rets)
        idx_5 = max(0, math.floor(0.05 * n_rets) - 1)
        var_95 = float(-sorted_rets[idx_5])
        tail_losses = sorted_rets[sorted_rets <= sorted_rets[idx_5]]
        cvar_95 = float(-np.mean(tail_losses)) if len(tail_losses) else var_95

        if std_r > 1e-12:
            ret_skew = float(skew(rets, bias=False)) if n_rets >= 3 else None
            ret_kurt_excess = float(kurtosis(rets, fisher=True, bias=False)) if n_rets >= 4 else None
            ret_kurt_raw = float(kurtosis(rets, fisher=False, bias=False)) if n_rets >= 4 else None
        else:
            dist_reason = "zero_return_variance"

        p95 = float(np.percentile(rets, 95))
        p5 = float(np.percentile(rets, 5))
        if abs(p5) > 1e-12:
            tail_ratio = abs(p95) / abs(p5)
    else:
        vol_reason = sharpe_reason = sortino_reason = calmar_reason = omega_reason = dist_reason = "insufficient_return_observations"

    # Exposure & Turnover
    if "shares" in ledger[0]:
        exposure = sum(abs(r["shares"]) > 0 for r in ledger) / n_bars
    else:
        exposure = sum(abs(r.get("invested", 0.0)) > 1e-7 for r in ledger) / n_bars

    traded_notional = sum(float(f["quantity"]) * float(f.get("execution_price", f["price"])) for f in fills)
    avg_equity = float(np.mean(equities))
    turnover = (traded_notional / avg_equity) if avg_equity > 0 else None
    cost_drag_bps = (total_cost / traded_notional * 10000.0) if traded_notional > 0 else None
    cost_drag_pct = (total_cost / capital) if capital > 0 else None

    # Trade analytics
    trades = extract_round_trip_trades(fills, ledger)
    wins = [t for t in trades if t["net_pnl"] > 0]
    losses_t = [t for t in trades if t["net_pnl"] < 0]
    win_rate = (len(wins) / len(trades)) if trades else None
    gross_wins = sum(t["net_pnl"] for t in wins)
    gross_losses = abs(sum(t["net_pnl"] for t in losses_t))
    profit_factor = (gross_wins / gross_losses) if gross_losses > 1e-12 else None
    avg_win = (gross_wins / len(wins)) if wins else None
    avg_loss = (gross_losses / len(losses_t)) if losses_t else None
    payoff_ratio = (avg_win / avg_loss) if (avg_win is not None and avg_loss and avg_loss > 1e-12) else None
    expectancy = (sum(t["net_pnl"] for t in trades) / len(trades)) if trades else None

    max_win_streak = max_loss_streak = cur_w = cur_l = 0
    for t in trades:
        if t["net_pnl"] > 0:
            cur_w += 1
            cur_l = 0
            max_win_streak = max(max_win_streak, cur_w)
        elif t["net_pnl"] < 0:
            cur_l += 1
            cur_w = 0
            max_loss_streak = max(max_loss_streak, cur_l)

    # Monthly & Annual return tables
    eq_series = pd.Series(equities, index=timestamps)
    ret_series = eq_series.pct_change().dropna()
    monthly_table: dict[str, float] = {}
    annual_table: dict[str, float] = {}
    if not ret_series.empty:
        for period, grp in ret_series.groupby(ret_series.index.strftime("%Y-%m")):
            monthly_table[str(period)] = float((1.0 + grp).prod() - 1.0)
        for yr, grp in ret_series.groupby(ret_series.index.strftime("%Y")):
            annual_table[str(yr)] = float((1.0 + grp).prod() - 1.0)

    # Breakdowns by weekday, month, symbol
    by_weekday: dict[str, float] = {}
    by_month: dict[str, float] = {}
    by_symbol: dict[str, float] = {}
    for t in trades:
        exit_ts = pd.Timestamp(t["exit_time"])
        wd = exit_ts.day_name()
        mo = exit_ts.strftime("%Y-%m")
        sym = t["symbol"] or "SINGLE"
        by_weekday[wd] = by_weekday.get(wd, 0.0) + t["net_pnl"]
        by_month[mo] = by_month.get(mo, 0.0) + t["net_pnl"]
        by_symbol[sym] = by_symbol.get(sym, 0.0) + t["net_pnl"]

    # Benchmark stats
    alpha = beta = corr = info_ratio = tracking_err = up_cap = down_cap = None
    bench_reason = "benchmark_not_provided"
    if benchmark_returns is not None and len(benchmark_returns) == n_rets and n_rets >= 2:
        b = np.array(benchmark_returns, dtype=float)
        var_b = float(np.var(b, ddof=1))
        std_b = float(np.std(b, ddof=1))
        std_r = float(np.std(rets, ddof=1))
        diff = rets - b
        te_raw = float(np.std(diff, ddof=1))
        tracking_err = te_raw * math.sqrt(periods_per_year)
        info_ratio = (float(np.mean(diff)) / te_raw * math.sqrt(periods_per_year)) if te_raw > 1e-12 else None
        if var_b > 1e-12:
            cov = float(np.cov(rets, b, ddof=1)[0, 1])
            beta = cov / var_b
            alpha = (float(np.mean(rets)) - beta * float(np.mean(b))) * periods_per_year
        if std_b > 1e-12 and std_r > 1e-12:
            corr = float(np.corrcoef(rets, b)[0, 1])
        up_mask = b > 0
        down_mask = b < 0
        if up_mask.any() and abs(float(np.mean(b[up_mask]))) > 1e-12:
            up_cap = float(np.mean(rets[up_mask]) / np.mean(b[up_mask]))
        if down_mask.any() and abs(float(np.mean(b[down_mask]))) > 1e-12:
            down_cap = float(np.mean(rets[down_mask]) / np.mean(b[down_mask]))
        bench_reason = None

    detailed = {
        "total_return": _metric(total_return, unit="ratio", formula="(final_equity / capital) - 1", sample_size=n_bars),
        "cagr": _metric(cagr, unit="ratio/year", formula="(final_equity / capital)^(1 / years) - 1", sample_size=n_bars, undefined_reason=cagr_reason),
        "gross_pnl": _metric(gross_pnl, unit="INR", formula="net_pnl + total_cost", sample_size=n_bars),
        "net_pnl": _metric(net_pnl, unit="INR", formula="final_equity - initial_capital", sample_size=n_bars),
        "total_cost": _metric(total_cost, unit="INR", formula="sum(fill.total_cost)", sample_size=len(fills)),
        "total_slippage": _metric(total_slippage, unit="INR", formula="sum(fill.slippage_cost)", sample_size=len(fills)),
        "volatility": _metric(vol, unit="ratio/year", formula="std(r, ddof=1) * sqrt(252)", sample_size=n_rets, undefined_reason=vol_reason),
        "downside_deviation": _metric(dd_dev, unit="ratio/year", formula="sqrt(mean(min(r, 0)^2)) * sqrt(252)", sample_size=n_rets, undefined_reason=sortino_reason),
        "max_drawdown": _metric(max_dd, unit="ratio", formula="max(1 - equity / running_peak)", sample_size=n_bars),
        "max_drawdown_duration": _metric(float(dd_duration), unit="bars", formula="max consecutive bars with drawdown > 0", sample_size=n_bars),
        "ulcer_index": _metric(ulcer_index, unit="pct", formula="sqrt(mean((drawdown * 100)^2))", sample_size=n_bars),
        "var_95": _metric(var_95, unit="ratio", formula="-quantile_0.05(returns)", sample_size=n_rets, undefined_reason=dist_reason),
        "cvar_95": _metric(cvar_95, unit="ratio", formula="-mean(returns <= quantile_0.05)", sample_size=n_rets, undefined_reason=dist_reason),
        "skewness": _metric(ret_skew, unit="ratio", formula="sample skewness of bar returns", sample_size=n_rets, undefined_reason=dist_reason),
        "kurtosis_raw": _metric(ret_kurt_raw, unit="ratio", formula="sample non-excess kurtosis of bar returns", sample_size=n_rets, undefined_reason=dist_reason),
        "kurtosis_excess": _metric(ret_kurt_excess, unit="ratio", formula="sample excess kurtosis of bar returns", sample_size=n_rets, undefined_reason=dist_reason),
        "tail_ratio": _metric(tail_ratio, unit="ratio", formula="|p95(r)| / |p5(r)|", sample_size=n_rets, undefined_reason=dist_reason),
        "sharpe": _metric(sharpe, unit="ratio", formula="(mean(r) / std(r, ddof=1)) * sqrt(252)", sample_size=n_rets, undefined_reason=sharpe_reason),
        "sortino": _metric(sortino, unit="ratio", formula="(mean(r) / downside_dev) * sqrt(252)", sample_size=n_rets, undefined_reason=sortino_reason),
        "calmar": _metric(calmar, unit="ratio", formula="cagr / max_drawdown", sample_size=n_bars, undefined_reason=calmar_reason),
        "omega": _metric(omega, unit="ratio", formula="sum(max(r, 0)) / sum(max(-r, 0))", sample_size=n_rets, undefined_reason=omega_reason),
        "information_ratio": _metric(info_ratio, unit="ratio", formula="mean(r - b) / std(r - b, ddof=1) * sqrt(252)", sample_size=n_rets, undefined_reason=bench_reason),
        "profit_factor": _metric(profit_factor, unit="ratio", formula="sum(winning_net_pnl) / |sum(losing_net_pnl)|", sample_size=len(trades), undefined_reason="no_losing_trades" if profit_factor is None else None),
        "payoff_ratio": _metric(payoff_ratio, unit="ratio", formula="avg_win / avg_loss", sample_size=len(trades), undefined_reason="insufficient_win_or_loss_trades" if payoff_ratio is None else None),
        "expectancy": _metric(expectancy, unit="INR/trade", formula="mean(trade.net_pnl)", sample_size=len(trades), undefined_reason="no_completed_trades" if expectancy is None else None),
        "win_rate": _metric(win_rate, unit="ratio", formula="winning_trades / total_trades", sample_size=len(trades), undefined_reason="no_completed_trades" if win_rate is None else None),
        "exposure": _metric(exposure, unit="ratio", formula="invested_bars / total_bars", sample_size=n_bars),
        "turnover": _metric(turnover, unit="ratio", formula="sum(fill_notional) / mean(equity)", sample_size=len(fills)),
        "cost_drag_bps": _metric(cost_drag_bps, unit="bps", formula="(total_cost / traded_notional) * 10000", sample_size=len(fills), undefined_reason="zero_traded_notional" if cost_drag_bps is None else None),
        "cost_drag_pct": _metric(cost_drag_pct, unit="ratio", formula="total_cost / initial_capital", sample_size=len(fills)),
        "alpha": _metric(alpha, unit="ratio/year", formula="(mean(r) - beta * mean(b)) * 252", sample_size=n_rets, undefined_reason=bench_reason),
        "beta": _metric(beta, unit="ratio", formula="cov(r, b) / var(b)", sample_size=n_rets, undefined_reason=bench_reason),
        "correlation": _metric(corr, unit="ratio", formula="corr(r, b)", sample_size=n_rets, undefined_reason=bench_reason),
        "up_capture": _metric(up_cap, unit="ratio", formula="mean(r | b > 0) / mean(b | b > 0)", sample_size=n_rets, undefined_reason=bench_reason),
        "down_capture": _metric(down_cap, unit="ratio", formula="mean(r | b < 0) / mean(b | b < 0)", sample_size=n_rets, undefined_reason=bench_reason),
        "tracking_error": _metric(tracking_err, unit="ratio/year", formula="std(r - b, ddof=1) * sqrt(252)", sample_size=n_rets, undefined_reason=bench_reason),
    }

    summary = {
        "total_return": total_return,
        "gross_pnl": gross_pnl,
        "net_pnl": net_pnl,
        "total_cost": total_cost,
        "max_drawdown": max_dd,
        "exposure": exposure,
        "sharpe": sharpe,
        "sortino": sortino,
        "calmar": calmar,
        "cagr": cagr,
        "volatility": vol,
        "win_rate": win_rate,
        "profit_factor": profit_factor,
        "turnover": turnover,
        "cost_drag_bps": cost_drag_bps,
        "trade_count": len(trades),
        "max_win_streak": max_win_streak,
        "max_loss_streak": max_loss_streak,
    }
    return {
        "summary": summary,
        "detailed": detailed,
        "trades": trades,
        "monthly_returns": monthly_table,
        "annual_returns": annual_table,
        "breakdowns": {
            "weekday": by_weekday,
            "month": by_month,
            "symbol": by_symbol,
        },
    }
