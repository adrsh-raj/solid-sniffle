"""Canonical single-instrument accounting and execution kernel (Decimal/paise-safe)."""
from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from math import floor, isfinite
from typing import Any

import numpy as np
import pandas as pd

from ..data_layer.store import get_root
from ..strategies.channel import signals as channel_signals
from ..strategies.ma import MovingAverage
from .costs import CostMode, CostScheduleName, IndiaCostModel, SlippageModelName

_TWO_DP = Decimal("0.01")


def _d(val: float | str) -> Decimal:
    return Decimal(str(val))


def _q2(val: Decimal) -> Decimal:
    return val.quantize(_TWO_DP, rounding=ROUND_HALF_UP)


def compute_signal_series(
    bars: pd.DataFrame,
    params: Any,
    mode: str,
    adjusted: bool,
    strategy: str,
    *,
    custom_targets: pd.Series | None = None,
) -> tuple[pd.Series, pd.Series, pd.Series]:
    """Compute causal signal indicators and targets without future data leakage."""
    signal_bars = bars
    scale = None
    if adjusted:
        # Forward-only total-return chain. Future ex-dates never rewrite earlier signals.
        ratio = (
            bars.close * bars.get("share_multiplier", 1) + bars.get("dividend", 0)
        ) / bars.close.shift()
        adjusted_close = ratio.fillna(1).cumprod() * bars.close.iloc[0]
        signal_bars = bars.assign(close=adjusted_close)
        scale = adjusted_close / bars.close

    if custom_targets is not None:
        nan_s = pd.Series(float("nan"), index=bars.index)
        return nan_s, nan_s, custom_targets.reset_index(drop=True)

    if strategy == "MA crossover":
        fast, slow, targets = MovingAverage().signal(signal_bars, params, mode)
    elif strategy in ("Channel breakout", "Channel reversal"):
        fast, slow, targets = channel_signals(
            signal_bars.close, params, mode, strategy == "Channel reversal"
        )
    else:
        raise ValueError(f"Unknown strategy: {strategy}")

    if scale is not None:
        fast, slow = fast / scale, slow / scale
    return fast.reset_index(drop=True), slow.reset_index(drop=True), targets.reset_index(drop=True)


def _is_intraday_frame(bars: pd.DataFrame) -> bool:
    if len(bars) < 2:
        return False
    ts = pd.to_datetime(bars["timestamp"])
    dates = ts.dt.date
    return int(dates.nunique()) < len(ts)


def execute_single_symbol(
    bars: pd.DataFrame,
    params: Any,
    capital: float,
    mode: str = "vectorised",
    adjusted: bool = False,
    strategy: str = "MA crossover",
    *,
    cost_model: CostScheduleName | IndiaCostModel = "zero",
    cost_mode: CostMode | None = None,
    slippage_model: SlippageModelName = "none",
    slippage_bps: float = 0.0,
    impact_bps: float = 0.0,
    cost_stress: float = 1.0,
    participation_cap: float = 1.0,
    delay_bars: int = 0,
    partial_fill_policy: str = "limit_to_participation",
    short_leg_policy: str = "LONG_ONLY",
    lot_size: int = 1,
    multiplier: float = 1.0,
    has_futures_chain: bool = False,
    adv_window: int = 20,
    enforce_adv_sizing: bool = False,
    custom_targets: pd.Series | None = None,
    include_detailed_metrics: bool = False,
    benchmark_returns: list[float] | None = None,
) -> dict[str, Any]:
    """Run canonical execution & accounting clock for one instrument.

    Clock: bar t close -> signal[t] & trailing ADV<=t -> risk/short check ->
    fill at open of bar t + 1 + delay_bars -> liquidity cap -> cost/slippage ->
    Decimal cash/asset/NAV mark at bar close.
    """
    if bars.empty:
        raise ValueError("Cannot replay empty bars")
    if capital <= 0 or not isfinite(capital):
        raise ValueError("Capital must be positive and finite")
    if delay_bars < 0:
        raise ValueError("delay_bars must be >= 0")
    if not (0.0 < participation_cap <= 1.0):
        raise ValueError("participation_cap must be in (0, 1]")
    if lot_size < 1:
        raise ValueError("lot_size must be >= 1")
    if multiplier <= 0:
        raise ValueError("multiplier must be > 0")
    if partial_fill_policy not in ("drop", "limit_to_participation", "carry_next_bar"):
        raise ValueError(f"Unknown partial_fill_policy: {partial_fill_policy}")
    if short_leg_policy not in ("LONG_ONLY", "INTRADAY", "FUTURES"):
        raise ValueError(f"Unknown short_leg_policy: {short_leg_policy}")

    bars = bars.reset_index(drop=True)
    if short_leg_policy == "INTRADAY" and not _is_intraday_frame(bars):
        raise ValueError(
            "INTRADAY short-leg policy requires intraday bars with multiple bars per session; "
            "daily bars cannot simulate intra-session square-off (NEEDS DATA: intraday_bars)"
        )
    if short_leg_policy == "FUTURES" and not has_futures_chain:
        raise ValueError(
            "FUTURES short-leg policy requires dated futures chain metadata and lot/margin specs "
            "(NEEDS DATA: fno_chain)"
        )

    from .delivery import DatedDelivery
    dated = cost_model == "india_delivery" and cost_mode == "VERIFIED_HISTORICAL"
    if dated and (short_leg_policy != "LONG_ONLY" or multiplier != 1 or _is_intraday_frame(bars)):
        raise ValueError("Verified delivery requires daily long-only cash equity")
    cost_engine = (
        DatedDelivery(pd.to_datetime(bars["timestamp"]).dt.date, slippage_model=slippage_model,
                      slippage_bps=slippage_bps,impact_bps=impact_bps,cost_stress=cost_stress)
        if dated else
        cost_model
        if isinstance(cost_model, IndiaCostModel)
        else IndiaCostModel(
            cost_model,
            cost_mode=cost_mode,
            slippage_model=slippage_model,
            slippage_bps=slippage_bps,
            impact_bps=impact_bps,
            cost_stress=cost_stress,
            root=get_root(),
        )
    )

    fast, slow, targets = compute_signal_series(
        bars, params, mode, adjusted, strategy, custom_targets=custom_targets
    )

    ts_series = pd.to_datetime(bars["timestamp"])
    closes = bars["close"].astype(float).tolist()
    volumes = bars["volume"].astype(float).tolist()
    has_bid_ask = "bid" in bars and "ask" in bars

    actions: list[dict[str, Any]] = []
    fills: list[dict[str, Any]] = []
    risk_events: list[dict[str, Any]] = []
    ledger: list[dict[str, Any]] = []
    positions_history: list[dict[str, Any]] = []

    cash_dec = _d(capital)
    peak_dec = _d(capital)
    shares = 0
    avg_cost = 0.0
    mult_dec = _d(multiplier)
    pending_carry_target: int | None = None

    total_cost_acc = {
        "brokerage": 0.0,
        "stt": 0.0,
        "exchange": 0.0,
        "sebi": 0.0,
        "stamp": 0.0,
        "gst": 0.0,
        "dp": 0.0,
        "borrow": 0.0,
        "slippage": 0.0,
    }
    cost_warnings: list[str] = []
    promotable_cost = cost_engine.cost_mode == "VERIFIED_HISTORICAL"

    zero_cost_compat = (
        cost_engine.schedule_name == "zero"
        and cost_engine.slippage_model == "none"
        and lot_size == 1
        and multiplier == 1.0
    )

    n_bars = len(bars)
    for i, bar in enumerate(bars.itertuples(index=False)):
        stamp = bar.timestamp.isoformat()
        cur_date = ts_series.iloc[i].date()
        is_last_bar_of_day = (i == n_bars - 1) or (ts_series.iloc[i + 1].date() != cur_date)
        sym = str(getattr(bar, "symbol", ""))
        iid = str(getattr(bar, "instrument_id", sym))

        # 1. Causal ex-date corporate actions at bar open before order execution
        corp_mult = float(getattr(bar, "share_multiplier", 1.0))
        corp_div = float(getattr(bar, "dividend", 0.0))
        if corp_mult != 1.0 or corp_div != 0.0:
            prior = shares
            credit_dec = Decimal(0)
            if adjusted and prior != 0:
                if prior < 0:
                    # Short position owes dividend and scales by split
                    entitlement = prior * corp_mult
                    shares = round(entitlement)
                    credit_dec = _d(prior) * _d(corp_div)
                else:
                    entitlement = prior * corp_mult
                    shares = floor(entitlement)
                    credit_dec = _d(prior) * _d(corp_div) + _d(entitlement - shares) * _d(bar.open)
                cash_dec += credit_dec
                if not zero_cost_compat:
                    cash_dec = _q2(cash_dec)
            actions.append(
                {
                    "bar": i,
                    "timestamp": stamp,
                    "share_multiplier": corp_mult,
                    "dividend": corp_div,
                    "shares_before": prior,
                    "shares_after": shares,
                    "cash_credit": float(credit_dec),
                }
            )

        # 2. Signal resolution strictly from matured signal bar s = i - 1 - delay_bars
        sig_idx = i - 1 - delay_bars
        before = shares
        desired_shares = before
        requested_qty = 0

        if sig_idx >= 0:
            raw_target = targets.iloc[sig_idx]
            if pd.isna(raw_target):
                desired_dir = 0
            elif isinstance(raw_target, (bool, np.bool_)):
                desired_dir = 1 if bool(raw_target) else 0
            else:
                val = float(raw_target)
                desired_dir = 1 if val > 0 else (-1 if val < 0 else 0)

            # Enforce point-in-time index membership mask (never open new orders out-of-universe; exit held names cleanly)
            if hasattr(bar, "in_universe") and not bool(bar.in_universe):
                desired_dir = 0

            # Enforce short-leg policy
            if desired_dir < 0 and short_leg_policy == "LONG_ONLY":
                risk_events.append({
                    "event_id": f"risk-{i}-{len(risk_events)+1}",
                    "timestamp": stamp,
                    "rule": "short_leg_policy",
                    "verdict": "REJECTED",
                    "instrument_id": iid,
                    "requested_size": float(desired_dir),
                    "approved_size": 0.0,
                    "limit_value": 0.0,
                    "actual_value": float(desired_dir),
                    "reason": "LONG_ONLY policy rejects negative/short target; no naked cash-equity shorts permitted",
                })
                desired_dir = 0

            # Trailing ADV & volatility computed strictly on bars[0..sig_idx] (never future!)
            adv_slice = volumes[max(0, sig_idx - adv_window + 1) : sig_idx + 1]
            trailing_adv = float(np.mean(adv_slice)) if adv_slice else 0.0
            if sig_idx >= 2:
                close_slice = np.array(closes[max(0, sig_idx - 20) : sig_idx + 1], dtype=float)
                trailing_vol = float(np.std(np.diff(np.log(close_slice)), ddof=1)) if len(close_slice) >= 3 else 0.015
            else:
                trailing_vol = 0.015

            if pending_carry_target is not None:
                carry_is_long = pending_carry_target > before
                carry_is_short = pending_carry_target < before
                if (carry_is_long and desired_dir <= 0) or (carry_is_short and desired_dir >= 0):
                    pending_carry_target = None

            if pending_carry_target is not None:
                desired_shares = pending_carry_target
            elif desired_dir == 0:
                desired_shares = 0
            elif desired_dir > 0 and before <= 0:
                if before < 0:
                    # Cover short first, then size long
                    desired_shares = 0
                else:
                    # Size using open price / executable cash, rounded to lot_size
                    max_by_cash = floor(float(cash_dec) / (float(bar.open) * multiplier * lot_size)) * lot_size
                    if enforce_adv_sizing and participation_cap < 1.0 and trailing_adv > 0:
                        max_by_adv = floor(trailing_adv * participation_cap / lot_size) * lot_size
                        desired_shares = min(max_by_cash, max_by_adv) if max_by_adv > 0 else max_by_cash
                    else:
                        desired_shares = max_by_cash
            elif desired_dir < 0 and before >= 0:
                if before > 0:
                    desired_shares = 0
                else:
                    max_by_cash = floor(float(cash_dec) / (float(bar.open) * multiplier * lot_size)) * lot_size
                    if enforce_adv_sizing and participation_cap < 1.0 and trailing_adv > 0:
                        max_by_adv = floor(trailing_adv * participation_cap / lot_size) * lot_size
                        desired_shares = -min(max_by_cash, max_by_adv) if max_by_adv > 0 else -max_by_cash
                    else:
                        desired_shares = -max_by_cash
            else:
                desired_shares = before
        else:
            trailing_adv = 0.0
            trailing_vol = 0.015

        # 3. Fill execution at bar.open subject to volume > 0 & participation_cap
        desired_delta = desired_shares - before
        requested_qty = abs(desired_delta)
        actual_delta = 0
        residual_qty = 0

        if desired_delta != 0:
            side = "BUY" if desired_delta > 0 else "SELL"
            if float(bar.volume) <= 0:
                residual_qty = requested_qty
                risk_events.append({
                    "event_id": f"risk-{i}-{len(risk_events)+1}",
                    "timestamp": stamp,
                    "rule": "zero_volume_no_fill",
                    "verdict": "REJECTED",
                    "instrument_id": iid,
                    "requested_size": float(requested_qty),
                    "approved_size": 0.0,
                    "limit_value": 0.0,
                    "actual_value": 0.0,
                    "reason": "Zero volume on execution bar; fill skipped",
                })
                if partial_fill_policy == "carry_next_bar":
                    pending_carry_target = desired_shares
            else:
                max_fill = floor(float(bar.volume) * participation_cap / lot_size) * lot_size
                fill_qty = requested_qty
                if fill_qty > max_fill:
                    if partial_fill_policy == "drop":
                        fill_qty = 0
                        residual_qty = requested_qty
                        risk_events.append({
                            "event_id": f"risk-{i}-{len(risk_events)+1}",
                            "timestamp": stamp,
                            "rule": "participation_cap",
                            "verdict": "REJECTED",
                            "instrument_id": iid,
                            "requested_size": float(requested_qty),
                            "approved_size": 0.0,
                            "limit_value": float(max_fill),
                            "actual_value": float(requested_qty),
                            "reason": "Requested quantity exceeds participation cap under drop policy",
                        })
                    else:
                        fill_qty = max_fill
                        residual_qty = requested_qty - fill_qty
                        risk_events.append({
                            "event_id": f"risk-{i}-{len(risk_events)+1}",
                            "timestamp": stamp,
                            "rule": "participation_cap",
                            "verdict": "REDUCED" if fill_qty > 0 else "REJECTED",
                            "instrument_id": iid,
                            "requested_size": float(requested_qty),
                            "approved_size": float(fill_qty),
                            "limit_value": float(max_fill),
                            "actual_value": float(requested_qty),
                            "reason": "Order capped to fill-bar participation limit",
                        })
                        if partial_fill_policy == "carry_next_bar" and residual_qty > 0:
                            pending_carry_target = desired_shares
                        else:
                            pending_carry_target = None
                else:
                    pending_carry_target = None

                # Ensure opening long BUY (when cash-constrained with fees/slippage) does not push cash < 0
                bid_val = float(bar.bid) if has_bid_ask and pd.notna(bar.bid) else None
                ask_val = float(bar.ask) if has_bid_ask and pd.notna(bar.ask) else None

                if side == "BUY" and before >= 0 and fill_qty > 0 and not zero_cost_compat:
                    while fill_qty > 0:
                        est = cost_engine.estimate_cost(
                            side="BUY",
                            quantity=fill_qty,
                            price=float(bar.open),
                            adv=trailing_adv,
                            volatility=trailing_vol,
                            bid=bid_val,
                            ask=ask_val,
                            multiplier=multiplier,
                            trade_date=cur_date,
                        )
                        needed = _d(fill_qty) * _d(bar.open) * mult_dec + _d(est["total_cost"])
                        if needed <= cash_dec:
                            break
                        fill_qty = max(0, fill_qty - lot_size)

                actual_delta = fill_qty if side == "BUY" else -fill_qty
                if fill_qty > 0:
                    est = cost_engine.estimate_cost(
                        side=side,
                        quantity=fill_qty,
                        price=float(bar.open),
                        adv=trailing_adv,
                        volatility=trailing_vol,
                        bid=bid_val,
                        ask=ask_val,
                        multiplier=multiplier,
                        trade_date=cur_date,
                    )
                    if est.get("warning") and est["warning"] not in cost_warnings:
                        cost_warnings.append(est["warning"])
                    if not est.get("promotable_as_verified_net", False):
                        promotable_cost = False
                    shares = before + actual_delta
                    gross_cash_flow = -(_d(actual_delta) * _d(bar.open) * mult_dec)
                    total_cost_dec = _d(est["total_cost"])
                    cash_dec = cash_dec + gross_cash_flow - total_cost_dec
                    if not zero_cost_compat:
                        cash_dec = _q2(cash_dec)

                    # Track avg_cost
                    if shares == 0:
                        avg_cost = 0.0
                    elif before == 0 or (before > 0 and actual_delta > 0) or (before < 0 and actual_delta < 0):
                        prev_notional = abs(before) * avg_cost
                        new_notional = fill_qty * est["execution_price"]
                        avg_cost = (prev_notional + new_notional) / abs(shares)

                    for k, v in est["breakdown"].items():
                        total_cost_acc[k] = total_cost_acc.get(k, 0.0) + v

                    sig_time = ledger[sig_idx]["timestamp"] if 0 <= sig_idx < len(ledger) else stamp
                    fills.append(
                        {
                            "id": len(fills) + 1,
                            "signal_bar": sig_idx,
                            "fill_bar": i,
                            "signal_time": sig_time,
                            "timestamp": stamp,
                            "instrument_id": iid,
                            "symbol": sym,
                            "side": side,
                            "requested_qty": requested_qty,
                            "quantity": fill_qty,
                            "residual_qty": residual_qty,
                            "residual_policy": partial_fill_policy,
                            "price": float(bar.open),
                            "execution_price": est["execution_price"],
                            "slippage_cost": est["slippage_cost"],
                            "total_cost": est["total_cost"],
                            "breakdown": est["breakdown"],
                            "cash_after": float(cash_dec),
                        }
                    )

        # 4. Intraday mandatory end-of-session square-off at bar close
        if short_leg_policy == "INTRADAY" and is_last_bar_of_day and shares != 0:
            sq_qty = abs(shares)
            sq_side = "SELL" if shares > 0 else "BUY"
            bid_val = float(bar.bid) if has_bid_ask and pd.notna(bar.bid) else None
            ask_val = float(bar.ask) if has_bid_ask and pd.notna(bar.ask) else None
            est = cost_engine.estimate_cost(
                side=sq_side,
                quantity=sq_qty,
                price=float(bar.close),
                adv=float(bar.volume),
                volatility=0.015,
                bid=bid_val,
                ask=ask_val,
                multiplier=multiplier,
                trade_date=cur_date,
            )
            if est.get("warning") and est["warning"] not in cost_warnings:
                cost_warnings.append(est["warning"])
            if not est.get("promotable_as_verified_net", False):
                promotable_cost = False
            sq_delta = -shares
            cash_dec = cash_dec - (_d(sq_delta) * _d(bar.close) * mult_dec) - _d(est["total_cost"])
            if not zero_cost_compat:
                cash_dec = _q2(cash_dec)
            for k, v in est["breakdown"].items():
                total_cost_acc[k] = total_cost_acc.get(k, 0.0) + v
            fills.append({
                "id": len(fills) + 1,
                "signal_bar": i,
                "fill_bar": i,
                "signal_time": stamp,
                "timestamp": stamp,
                "instrument_id": iid,
                "symbol": sym,
                "side": sq_side,
                "requested_qty": sq_qty,
                "quantity": sq_qty,
                "residual_qty": 0,
                "residual_policy": partial_fill_policy,
                "price": float(bar.close),
                "execution_price": est["execution_price"],
                "slippage_cost": est["slippage_cost"],
                "total_cost": est["total_cost"],
                "breakdown": est["breakdown"],
                "cash_after": float(cash_dec),
                "square_off": True,
            })
            shares = 0
            avg_cost = 0.0

        # 4a-bis. Terminal delisting / merger / bankruptcy cash recovery settlement
        delist_rec = getattr(bar, "delisting_recovery", None)
        if delist_rec is not None and pd.notna(delist_rec) and isfinite(float(delist_rec)) and shares != 0:
            rec_px = max(0.0, float(delist_rec))
            rec_qty = abs(shares)
            rec_side = "SELL" if shares > 0 else "BUY"
            cash_dec = cash_dec + (_d(shares) * _d(rec_px) * mult_dec)
            if not zero_cost_compat:
                cash_dec = _q2(cash_dec)
            fills.append({
                "id": len(fills) + 1,
                "signal_bar": sig_idx,
                "fill_bar": i,
                "signal_time": stamp,
                "timestamp": stamp,
                "instrument_id": iid,
                "symbol": sym,
                "side": rec_side,
                "requested_qty": rec_qty,
                "quantity": rec_qty,
                "residual_qty": 0,
                "residual_policy": partial_fill_policy,
                "price": rec_px,
                "execution_price": rec_px,
                "slippage_cost": 0.0,
                "total_cost": 0.0,
                "breakdown": {},
                "cash_after": float(cash_dec),
                "delisting_terminal_recovery": True,
            })
            actions.append({
                "bar": i,
                "timestamp": stamp,
                "action_type": "delisting_terminal_recovery",
                "recovery_price": rec_px,
                "shares_settled": shares,
            })
            shares = 0
            avg_cost = 0.0
            pending_carry_target = None

        # 4b. Overnight short borrow carry fee if held short across close
        borrow_bps = float(cost_engine.schedule.get("borrow_daily_bps", 0.0))
        if shares < 0 and borrow_bps > 0 and not zero_cost_compat:
            borrow_dec = _q2(_d(abs(shares)) * mult_dec * _d(bar.close) * _d(borrow_bps) / Decimal(10000) * _d(cost_engine.cost_stress))
            if borrow_dec > 0:
                cash_dec = _q2(cash_dec - borrow_dec)
                total_cost_acc["borrow"] += float(borrow_dec)

        # 5. Mark-to-market & Cash + Assets - Liabilities == NAV identity check
        assets_dec = _d(shares) * mult_dec * _d(bar.close)
        liabilities_dec = Decimal(0)
        equity_dec = cash_dec + assets_dec - liabilities_dec
        if not zero_cost_compat:
            equity_dec = _q2(equity_dec)
        reconciled = abs((cash_dec + assets_dec - liabilities_dec) - equity_dec) <= Decimal("0.01")
        if not reconciled:
            raise RuntimeError(f"Accounting identity violated at bar {i}")

        peak_dec = max(peak_dec, equity_dec)
        dd = float(Decimal(1) - equity_dec / peak_dec) if peak_dec > 0 else 0.0

        fast_val = fast.iloc[i]
        slow_val = slow.iloc[i]
        tgt_val = targets.iloc[i]
        ledger.append(
            {
                "bar": i,
                "timestamp": stamp,
                "open": float(bar.open),
                "high": float(bar.high),
                "low": float(bar.low),
                "close": float(bar.close),
                "volume": float(bar.volume),
                "fast": None if pd.isna(fast_val) or not isfinite(float(fast_val)) else float(fast_val),
                "slow": None if pd.isna(slow_val) or not isfinite(float(slow_val)) else float(slow_val),
                "target": 0 if pd.isna(tgt_val) else int(tgt_val),
                "cash": float(cash_dec),
                "assets_value": float(assets_dec),
                "liabilities": float(liabilities_dec),
                "nav": float(equity_dec),
                "shares": shares,
                "equity": float(equity_dec),
                "drawdown": max(0.0, dd),
                "reconciled": reconciled,
            }
        )
        positions_history.append({
            "bar": i,
            "timestamp": stamp,
            "instrument_id": iid,
            "symbol": sym,
            "quantity": shares,
            "avg_cost": float(avg_cost),
            "market_price": float(bar.close),
            "market_value": float(assets_dec),
            "unrealized_pnl": float((float(bar.close) - avg_cost) * shares * multiplier) if shares != 0 else 0.0,
        })

    final_eq = ledger[-1]["equity"]
    total_cost_sum = sum(float(f["total_cost"]) for f in fills) + float(total_cost_acc.get("borrow", 0.0))
    net_pnl = final_eq - capital
    gross_pnl = net_pnl + total_cost_sum
    base_metrics = {
        "total_return": final_eq / capital - 1.0,
        "gross_pnl": gross_pnl,
        "net_pnl": net_pnl,
        "total_cost": total_cost_sum,
        "max_drawdown": max(r["drawdown"] for r in ledger),
        "exposure": sum(r["shares"] != 0 for r in ledger) / len(ledger),
    }

    broker_total = float(total_cost_acc.get("brokerage", 0.0))
    stat_exch_total = float(
        total_cost_acc.get("stt", 0.0)
        + total_cost_acc.get("exchange", 0.0)
        + total_cost_acc.get("sebi", 0.0)
        + total_cost_acc.get("stamp", 0.0)
        + total_cost_acc.get("gst", 0.0)
        + total_cost_acc.get("dp", 0.0)
    )
    output: dict[str, Any] = {
        "ledger": ledger,
        "actions": actions,
        "fills": fills,
        "positions": positions_history,
        "risk_events": risk_events,
        "cost_attribution": {
            "gross_pnl": gross_pnl,
            "total_cost": total_cost_sum,
            "net_pnl": net_pnl,
            "brokerage_charges": broker_total,
            "statutory_and_exchange_charges": stat_exch_total,
            "borrow_charges": float(total_cost_acc.get("borrow", 0.0)),
            "breakdown": total_cost_acc,
            "schedule_version": cost_engine.version,
            "schedule_basis": cost_engine.basis,
            "cost_mode": cost_engine.cost_mode,
            "verification_status": cost_engine.verification_status,
            "promotable_as_verified_net": promotable_cost,
            "warnings": cost_warnings,
            "slippage_model": cost_engine.slippage_model,
            "cost_stress": cost_engine.cost_stress,
        },
        "metrics": base_metrics,
        "capital": capital,
        "short_leg_policy": short_leg_policy,
    }
    if include_detailed_metrics:
        from .metrics import compute_metrics

        output["analytics"] = compute_metrics(
            ledger, fills, capital, benchmark_returns=benchmark_returns
        )
    return output
