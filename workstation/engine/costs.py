"""Versioned India statutory/brokerage cost models and market-impact slippage models."""
from __future__ import annotations

import contextlib
import json
import math
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, Literal

import duckdb

from ..data_layer.store import connect

CostScheduleName = Literal[
    "zero",
    "india_delivery",
    "india_intraday",
    "india_futures",
    "upstox_delivery",
    "upstox_intraday",
    "upstox_futures",
]
SlippageModelName = Literal["none", "fixed_bps", "half_spread", "volatility_scaled", "sqrt_impact"]

_TWO_DP = Decimal("0.01")


def _q(val: Decimal) -> Decimal:
    return val.quantize(_TWO_DP, rounding=ROUND_HALF_UP)


# Illustrative baseline schedules plus Upstox API-calibrated schedules (queried via
# GET /v2/charges/brokerage on 2026-12-09). Live calibration overrides may also be
# stored in DuckDB reference_configs under key 'upstox_charges_calibrated'.
INDIA_SCHEDULES: dict[str, dict[str, Any]] = {
    "zero": {
        "version": "zero-v1",
        "effective_from": "2020-01-01",
        "basis": "zero-cost baseline (M1 compatibility)",
        "segment": "delivery",
        "brokerage_bps": 0.0,
        "brokerage_flat_inr": 0.0,
        "brokerage_max_inr": 0.0,
        "stt_buy_bps": 0.0,
        "stt_sell_bps": 0.0,
        "exchange_txn_bps": 0.0,
        "sebi_bps": 0.0,
        "stamp_buy_bps": 0.0,
        "gst_rate": 0.0,
        "dp_sell_inr": 0.0,
        "borrow_daily_bps": 0.0,
    },
    "india_delivery": {
        "version": "india-delivery-illustrative-2025.1",
        "effective_from": "2024-10-01",
        "basis": "illustrative",
        "segment": "delivery",
        "brokerage_bps": 0.0,
        "brokerage_flat_inr": 0.0,
        "brokerage_max_inr": 20.0,
        "stt_buy_bps": 10.0,
        "stt_sell_bps": 10.0,
        "exchange_txn_bps": 0.297,
        "sebi_bps": 0.01,
        "stamp_buy_bps": 1.5,
        "gst_rate": 0.18,
        "dp_sell_inr": 15.93,
        "borrow_daily_bps": 0.0,
    },
    "india_intraday": {
        "version": "india-intraday-illustrative-2025.1",
        "effective_from": "2024-10-01",
        "basis": "illustrative",
        "segment": "intraday",
        "brokerage_bps": 3.0,
        "brokerage_flat_inr": 0.0,
        "brokerage_max_inr": 20.0,
        "stt_buy_bps": 0.0,
        "stt_sell_bps": 2.5,
        "exchange_txn_bps": 0.297,
        "sebi_bps": 0.01,
        "stamp_buy_bps": 0.3,
        "gst_rate": 0.18,
        "dp_sell_inr": 0.0,
        "borrow_daily_bps": 0.0,
    },
    "india_futures": {
        "version": "india-futures-illustrative-2025.1",
        "effective_from": "2024-10-01",
        "basis": "illustrative",
        "segment": "futures",
        "brokerage_bps": 0.0,
        "brokerage_flat_inr": 20.0,
        "brokerage_max_inr": 20.0,
        "stt_buy_bps": 0.0,
        "stt_sell_bps": 2.0,
        "exchange_txn_bps": 0.173,
        "sebi_bps": 0.01,
        "stamp_buy_bps": 0.2,
        "gst_rate": 0.18,
        "dp_sell_inr": 0.0,
        "borrow_daily_bps": 0.0,
    },
    "upstox_delivery": {
        "version": "upstox-delivery-2026.1",
        "effective_from": "2026-12-09",
        "basis": "upstox_charges_api (DP4A / calibrated 2026-12-09)",
        "segment": "delivery",
        "brokerage_bps": 250.0,
        "brokerage_flat_inr": 0.0,
        "brokerage_max_inr": 20.0,
        "stt_buy_bps": 10.0,
        "stt_sell_bps": 10.0,
        "exchange_txn_bps": 0.3073,
        "sebi_bps": 0.01,
        "stamp_buy_bps": 1.5,
        "gst_rate": 0.18,
        "dp_sell_inr": 23.60,
        "borrow_daily_bps": 0.0,
    },
    "upstox_intraday": {
        "version": "upstox-intraday-2026.1",
        "effective_from": "2026-12-09",
        "basis": "upstox_charges_api (calibrated 2026-12-09)",
        "segment": "intraday",
        "brokerage_bps": 6.0,
        "brokerage_flat_inr": 0.0,
        "brokerage_max_inr": 20.0,
        "stt_buy_bps": 0.0,
        "stt_sell_bps": 2.5,
        "exchange_txn_bps": 0.3073,
        "sebi_bps": 0.01,
        "stamp_buy_bps": 0.3,
        "gst_rate": 0.18,
        "dp_sell_inr": 0.0,
        "borrow_daily_bps": 0.0,
    },
    "upstox_futures": {
        "version": "upstox-futures-2026.1",
        "effective_from": "2026-12-09",
        "basis": "upstox_charges_api (calibrated 2026-12-09)",
        "segment": "futures",
        "brokerage_bps": 0.0,
        "brokerage_flat_inr": 20.0,
        "brokerage_max_inr": 20.0,
        "stt_buy_bps": 0.0,
        "stt_sell_bps": 5.0,
        "exchange_txn_bps": 0.183,
        "sebi_bps": 0.01,
        "stamp_buy_bps": 0.2,
        "gst_rate": 0.18,
        "dp_sell_inr": 0.0,
        "borrow_daily_bps": 0.0,
    },
}


def get_effective_schedules(root: Path | None = None) -> dict[str, dict[str, Any]]:
    """Return built-in schedules merged with any live Upstox-calibrated schedules in DuckDB."""
    merged = {k: dict(v) for k, v in INDIA_SCHEDULES.items()}
    with contextlib.suppress(OSError, ValueError, duckdb.Error, json.JSONDecodeError):
        with connect(root) as db:
            row = db.execute(
                "SELECT payload_json FROM reference_configs WHERE key='upstox_charges_calibrated'"
            ).fetchone()
        if row and row[0]:
            payload = json.loads(row[0])
            for name, sched in (payload.get("schedules") or {}).items():
                if isinstance(sched, dict):
                    merged[name] = sched
    return merged


class IndiaCostModel:
    """Itemized statutory + brokerage + slippage model with stress multiplier."""

    def __init__(
        self,
        schedule_name: CostScheduleName = "zero",
        *,
        slippage_model: SlippageModelName = "none",
        slippage_bps: float = 0.0,
        impact_bps: float = 0.0,
        cost_stress: float = 1.0,
        custom_schedule: dict[str, Any] | None = None,
        root: Path | None = None,
    ) -> None:
        schedules = get_effective_schedules(root) if custom_schedule is None else INDIA_SCHEDULES
        if schedule_name not in schedules and custom_schedule is None:
            raise ValueError(f"Unknown cost schedule: {schedule_name}")
        if cost_stress <= 0 or not math.isfinite(cost_stress):
            raise ValueError("cost_stress must be finite and > 0")
        if slippage_bps < 0 or impact_bps < 0:
            raise ValueError("slippage_bps and impact_bps must be nonnegative")
        self.schedule_name = schedule_name
        self.schedule = dict(custom_schedule or schedules[schedule_name])
        self.version = str(self.schedule["version"])
        self.basis = str(self.schedule["basis"])
        self.slippage_model = slippage_model
        self.slippage_bps = float(slippage_bps)
        self.impact_bps = float(impact_bps)
        self.cost_stress = float(cost_stress)

    def _estimate_slippage_per_unit(
        self,
        *,
        quantity: int,
        price: float,
        adv: float,
        volatility: float,
        bid: float | None,
        ask: float | None,
    ) -> float:
        if quantity <= 0 or self.slippage_model == "none":
            return 0.0
        if self.slippage_model == "fixed_bps":
            return price * (self.slippage_bps / 10000.0)
        if self.slippage_model == "half_spread":
            if bid is None or ask is None:
                raise ValueError("half_spread slippage requires bid and ask columns")
            if bid <= 0 or ask < bid:
                raise ValueError("Invalid bid/ask quote for half_spread slippage")
            return 0.5 * (ask - bid)
        if self.slippage_model == "volatility_scaled":
            vol = max(volatility, 0.001) if math.isfinite(volatility) else 0.015
            return price * (self.slippage_bps / 10000.0) * (vol / 0.015)
        if self.slippage_model == "sqrt_impact":
            if adv <= 0 or not math.isfinite(adv):
                raise ValueError("sqrt_impact slippage requires positive trailing ADV")
            return price * (self.impact_bps / 10000.0) * math.sqrt(quantity / adv)
        raise ValueError(f"Unknown slippage model: {self.slippage_model}")

    def estimate_cost(
        self,
        *,
        side: str,
        segment: str | None = None,
        quantity: int,
        price: float,
        adv: float = 0.0,
        volatility: float = 0.0,
        bid: float | None = None,
        ask: float | None = None,
        multiplier: float = 1.0,
    ) -> dict[str, Any]:
        if side not in ("BUY", "SELL"):
            raise ValueError(f"Invalid side: {side}")
        if quantity <= 0:
            zero_bd = {
                "brokerage": 0.0,
                "stt": 0.0,
                "exchange": 0.0,
                "sebi": 0.0,
                "stamp": 0.0,
                "gst": 0.0,
                "dp": 0.0,
                "slippage": 0.0,
            }
            return {
                "execution_price": float(price),
                "slippage_cost": 0.0,
                "statutory_and_brokerage": 0.0,
                "total_cost": 0.0,
                "breakdown": zero_bd,
            }

        slip_per_unit = (
            self._estimate_slippage_per_unit(
                quantity=quantity,
                price=price,
                adv=adv,
                volatility=volatility,
                bid=bid,
                ask=ask,
            )
            * self.cost_stress
        )
        exec_price = price + slip_per_unit if side == "BUY" else max(0.01, price - slip_per_unit)
        slippage_cost = _q(Decimal(str(abs(exec_price - price))) * Decimal(quantity) * Decimal(str(multiplier)))
        notional = Decimal(str(exec_price)) * Decimal(quantity) * Decimal(str(multiplier))

        s = self.schedule
        stress = Decimal(str(self.cost_stress))

        if self.schedule_name == "zero":
            brokerage = stt = exchange = sebi = stamp = gst = dp = Decimal("0.00")
        else:
            raw_brok = notional * Decimal(str(s["brokerage_bps"])) / Decimal(10000)
            flat_brok = Decimal(str(s["brokerage_flat_inr"]))
            cap_brok = Decimal(str(s["brokerage_max_inr"]))
            if flat_brok > 0:
                brokerage = flat_brok
            elif cap_brok > 0:
                brokerage = min(raw_brok, cap_brok) if raw_brok > 0 else Decimal(0)
            else:
                brokerage = raw_brok
            brokerage = _q(brokerage * stress)

            stt_bps = Decimal(str(s["stt_buy_bps"] if side == "BUY" else s["stt_sell_bps"]))
            stt = _q(notional * stt_bps / Decimal(10000) * stress)
            exchange = _q(notional * Decimal(str(s["exchange_txn_bps"])) / Decimal(10000) * stress)
            sebi = _q(notional * Decimal(str(s["sebi_bps"])) / Decimal(10000) * stress)
            stamp_bps = Decimal(str(s["stamp_buy_bps"])) if side == "BUY" else Decimal(0)
            stamp = _q(notional * stamp_bps / Decimal(10000) * stress)
            taxable_base = brokerage + exchange + sebi
            gst = _q(taxable_base * Decimal(str(s["gst_rate"])))
            dp = _q(Decimal(str(s["dp_sell_inr"])) * stress) if side == "SELL" else Decimal("0.00")

        fees_total = brokerage + stt + exchange + sebi + stamp + gst + dp
        total_cost = fees_total + slippage_cost
        return {
            "execution_price": float(exec_price),
            "slippage_cost": float(slippage_cost),
            "statutory_and_brokerage": float(fees_total),
            "total_cost": float(total_cost),
            "breakdown": {
                "brokerage": float(brokerage),
                "stt": float(stt),
                "exchange": float(exchange),
                "sebi": float(sebi),
                "stamp": float(stamp),
                "gst": float(gst),
                "dp": float(dp),
                "slippage": float(slippage_cost),
            },
        }
