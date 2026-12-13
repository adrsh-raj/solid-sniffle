"""Versioned India statutory/brokerage cost registry (3 cost modes) and market-impact slippage."""
from __future__ import annotations

import contextlib
import json
import math
from datetime import UTC, date, datetime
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
    "india_options",
    "upstox_delivery",
    "upstox_intraday",
    "upstox_futures",
    "upstox_options",
]
CostMode = Literal["VERIFIED_HISTORICAL", "USER_CONFIGURED", "ILLUSTRATIVE"]
SlippageModelName = Literal["none", "fixed_bps", "half_spread", "volatility_scaled", "sqrt_impact"]

_TWO_DP = Decimal("0.01")


def _q(val: Decimal) -> Decimal:
    return val.quantize(_TWO_DP, rounding=ROUND_HALF_UP)


def _with_registry_defaults(name: str, raw: dict[str, Any]) -> dict[str, Any]:
    out = dict(raw)
    for num_key, default_val in (
        ("brokerage_bps", 0.0),
        ("brokerage_flat_inr", 0.0),
        ("brokerage_max_inr", 0.0),
        ("stt_buy_bps", 0.0),
        ("stt_sell_bps", 0.0),
        ("exchange_txn_bps", 0.0),
        ("sebi_bps", 0.0),
        ("stamp_buy_bps", 0.0),
        ("gst_rate", 0.18),
        ("dp_sell_inr", 0.0),
        ("borrow_daily_bps", 0.0),
    ):
        out.setdefault(num_key, default_val)
    seg_raw = str(out.get("classification") or out.get("segment") or "delivery")
    seg_norm = "NSE_FO" if seg_raw in ("futures", "options", "NSE_FO") else "NSE_EQ"
    out.setdefault("schedule_id", name)
    out.setdefault("exchange", "NSE")
    out.setdefault("segment", seg_norm)
    out.setdefault("classification", seg_raw if seg_raw in ("delivery", "intraday", "futures", "options") else "delivery")
    out.setdefault("effective_to", None)
    out.setdefault("gst_taxable_components", ["brokerage", "exchange", "sebi"])
    out.setdefault("dp_application_rule", "sell_delivery_only" if out.get("dp_sell_inr", 0) > 0 else "none")
    out.setdefault(
        "buy_side_rules",
        {
            "brokerage": out.get("brokerage_bps", 0) > 0 or out.get("brokerage_flat_inr", 0) > 0,
            "stt": out.get("stt_buy_bps", 0) > 0,
            "stamp_duty": out.get("stamp_buy_bps", 0) > 0,
            "exchange_and_sebi": out.get("exchange_txn_bps", 0) > 0 or out.get("sebi_bps", 0) > 0,
            "dp": False,
        },
    )
    out.setdefault(
        "sell_side_rules",
        {
            "brokerage": out.get("brokerage_bps", 0) > 0 or out.get("brokerage_flat_inr", 0) > 0,
            "stt": out.get("stt_sell_bps", 0) > 0,
            "stamp_duty": False,
            "exchange_and_sebi": out.get("exchange_txn_bps", 0) > 0 or out.get("sebi_bps", 0) > 0,
            "dp": out.get("dp_sell_inr", 0) > 0,
        },
    )
    is_upstox_verified = name.startswith("upstox_") and "upstox_charges_api" in str(out.get("basis", ""))
    out.setdefault(
        "verification_status",
        "VERIFIED" if is_upstox_verified else "ILLUSTRATIVE",
    )
    out.setdefault(
        "default_cost_mode",
        "VERIFIED_HISTORICAL" if is_upstox_verified else "ILLUSTRATIVE",
    )
    out.setdefault(
        "source_reference",
        "https://api.upstox.com/v2/charges/brokerage" if is_upstox_verified else str(out.get("basis", "illustrative")),
    )
    out.setdefault(
        "basis",
        out["source_reference"] if out.get("verification_status") == "VERIFIED" else "illustrative",
    )
    return out


# Illustrative baseline schedules plus Upstox API-calibrated schedules (queried via
# GET /v2/charges/brokerage on 2026-12-09). Live calibration overrides may also be
# stored in DuckDB reference_configs under key 'upstox_charges_calibrated', and historical
# schedules in DuckDB fee_schedule_registry.
INDIA_SCHEDULES: dict[str, dict[str, Any]] = {
    k: _with_registry_defaults(k, v)
    for k, v in {
        "zero": {
            "version": "zero-v1",
            "effective_from": "2020-01-01",
            "effective_to": None,
            "basis": "zero-cost baseline (M1 compatibility)",
            "classification": "delivery",
            "segment": "NSE_EQ",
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
            "effective_to": None,
            "basis": "illustrative",
            "classification": "delivery",
            "segment": "NSE_EQ",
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
            "effective_to": None,
            "basis": "illustrative",
            "classification": "intraday",
            "segment": "NSE_EQ",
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
            "effective_to": None,
            "basis": "illustrative",
            "classification": "futures",
            "segment": "NSE_FO",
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
        "india_options": {
            "version": "india-options-illustrative-2025.1",
            "effective_from": "2024-10-01",
            "effective_to": None,
            "basis": "illustrative",
            "classification": "options",
            "segment": "NSE_FO",
            "brokerage_bps": 0.0,
            "brokerage_flat_inr": 20.0,
            "brokerage_max_inr": 20.0,
            "stt_buy_bps": 0.0,
            "stt_sell_bps": 10.0,
            "exchange_txn_bps": 35.03,
            "sebi_bps": 0.01,
            "stamp_buy_bps": 0.3,
            "gst_rate": 0.18,
            "dp_sell_inr": 0.0,
            "borrow_daily_bps": 0.0,
        },
        "upstox_delivery": {
            "version": "upstox-delivery-2026.1",
            "effective_from": "2026-12-09",
            "effective_to": None,
            "basis": "upstox_charges_api (DP4A / calibrated 2026-12-09)",
            "classification": "delivery",
            "segment": "NSE_EQ",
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
            "effective_to": None,
            "basis": "upstox_charges_api (calibrated 2026-12-09)",
            "classification": "intraday",
            "segment": "NSE_EQ",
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
            "effective_to": None,
            "basis": "upstox_charges_api (calibrated 2026-12-09)",
            "classification": "futures",
            "segment": "NSE_FO",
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
        "upstox_options": {
            "version": "upstox-options-2026.1",
            "effective_from": "2026-12-09",
            "effective_to": None,
            "basis": "upstox_charges_api (reference statutory option schedule 2026-12-09)",
            "classification": "options",
            "segment": "NSE_FO",
            "brokerage_bps": 0.0,
            "brokerage_flat_inr": 20.0,
            "brokerage_max_inr": 20.0,
            "stt_buy_bps": 0.0,
            "stt_sell_bps": 10.0,
            "exchange_txn_bps": 35.03,
            "sebi_bps": 0.01,
            "stamp_buy_bps": 0.3,
            "gst_rate": 0.18,
            "dp_sell_inr": 0.0,
            "borrow_daily_bps": 0.0,
        },
    }.items()
}


def register_fee_schedule(
    schedule: dict[str, Any],
    *,
    root: Path | None = None,
) -> dict[str, Any]:
    """Persist an effective-dated cost schedule (verified historical or user-configured)."""
    sid = str(schedule.get("schedule_id") or "").strip()
    if not sid:
        raise ValueError("schedule_id is required")
    eff_from = date.fromisoformat(str(schedule["effective_from"])[:10]).isoformat()
    eff_to_raw = schedule.get("effective_to")
    eff_to = date.fromisoformat(str(eff_to_raw)[:10]).isoformat() if eff_to_raw else None
    if eff_to and eff_to < eff_from:
        raise ValueError("effective_to cannot precede effective_from")

    entry = _with_registry_defaults(sid, {**schedule, "effective_from": eff_from, "effective_to": eff_to})
    now = datetime.now(UTC).isoformat()
    with connect(root) as db:
        db.execute(
            "INSERT OR REPLACE INTO fee_schedule_registry VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                sid,
                entry["version"],
                entry["exchange"],
                entry["segment"],
                entry["classification"],
                entry["effective_from"],
                entry["effective_to"],
                entry.get("cost_mode", entry["default_cost_mode"]),
                entry["source_reference"],
                entry["verification_status"],
                json.dumps(entry),
                now,
            ],
        )
    return entry


def get_effective_schedules(root: Path | None = None) -> dict[str, dict[str, Any]]:
    """Return built-in schedules merged with calibrated Upstox overrides and DB fee registry."""
    merged = {k: dict(v) for k, v in INDIA_SCHEDULES.items()}
    with contextlib.suppress(OSError, ValueError, duckdb.Error, json.JSONDecodeError):
        with connect(root) as db:
            row = db.execute(
                "SELECT payload_json FROM reference_configs WHERE key='upstox_charges_calibrated'"
            ).fetchone()
            reg_rows = db.execute(
                "SELECT schedule_id, payload_json FROM fee_schedule_registry"
            ).fetchall()
        if row and row[0]:
            payload = json.loads(row[0])
            for name, sched in (payload.get("schedules") or {}).items():
                if isinstance(sched, dict):
                    merged[name] = _with_registry_defaults(name, sched)
        for sid, payload_json in reg_rows:
            if payload_json:
                merged[sid] = _with_registry_defaults(sid, json.loads(payload_json))
    return merged


class IndiaCostModel:
    """Itemized statutory + brokerage + slippage model with cost mode and date-range enforcement."""

    def __init__(
        self,
        schedule_name: CostScheduleName | str = "zero",
        *,
        cost_mode: CostMode | None = None,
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

        base_sched = custom_schedule if custom_schedule is not None else schedules[schedule_name]
        self.schedule_name = schedule_name
        self.schedule = _with_registry_defaults(schedule_name, base_sched)
        self.version = str(self.schedule["version"])
        self.basis = str(self.schedule["basis"])
        self.verification_status = str(self.schedule.get("verification_status", "ILLUSTRATIVE"))
        if cost_mode is not None:
            self.cost_mode: CostMode = cost_mode
        elif custom_schedule is not None:
            self.cost_mode = "USER_CONFIGURED"
        else:
            default_mode = str(self.schedule.get("default_cost_mode", "ILLUSTRATIVE"))
            self.cost_mode = default_mode if default_mode in ("VERIFIED_HISTORICAL", "USER_CONFIGURED", "ILLUSTRATIVE") else "ILLUSTRATIVE"

        if self.cost_mode == "VERIFIED_HISTORICAL" and self.verification_status != "VERIFIED":
            raise ValueError(
                f"Cost schedule '{schedule_name}' has status '{self.verification_status}' and cannot run under VERIFIED_HISTORICAL cost mode"
            )

        self.slippage_model = slippage_model
        self.slippage_bps = float(slippage_bps)
        self.impact_bps = float(impact_bps)
        self.cost_stress = float(cost_stress)

    def check_date_applicability(self, trade_date: date | datetime | str | None) -> tuple[bool, str | None]:
        """Validate whether schedule is effective on trade_date without retroactive assumption."""
        if trade_date is None and self.cost_mode == "VERIFIED_HISTORICAL" and self.schedule_name == "india_delivery":
            raise ValueError("Verified delivery requires a trade date")
        if trade_date is None or self.schedule_name == "zero":
            return True, None
        t_day = trade_date.date() if isinstance(trade_date, datetime) else (
            trade_date if isinstance(trade_date, date) else date.fromisoformat(str(trade_date)[:10])
        )
        eff_from = date.fromisoformat(str(self.schedule["effective_from"])[:10])
        eff_to_raw = self.schedule.get("effective_to")
        eff_to = date.fromisoformat(str(eff_to_raw)[:10]) if eff_to_raw else None
        if t_day < eff_from or (eff_to is not None and t_day > eff_to):
            msg = (
                f"Schedule '{self.schedule_name}' (effective {eff_from}..{eff_to or 'present'}) "
                f"applied outside verified range on {t_day.isoformat()}"
            )
            if self.cost_mode == "VERIFIED_HISTORICAL":
                raise ValueError(f"Retroactive fee application rejected under VERIFIED_HISTORICAL: {msg}")
            return False, msg
        return True, None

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
        trade_date: date | datetime | str | None = None,
    ) -> dict[str, Any]:
        if side not in ("BUY", "SELL"):
            raise ValueError(f"Invalid side: {side}")
        in_range, range_warn = self.check_date_applicability(trade_date)
        promotable = self.cost_mode == "VERIFIED_HISTORICAL" and in_range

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
                "brokerage_charges": 0.0,
                "statutory_and_exchange_charges": 0.0,
                "statutory_and_brokerage": 0.0,
                "total_cost": 0.0,
                "cost_mode": self.cost_mode,
                "promotable_as_verified_net": promotable,
                "warning": range_warn,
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
            dp = _q(Decimal(str(s["dp_sell_inr"])) * stress) if side == "SELL" else Decimal("0.00")
            components = dict(brokerage=brokerage, exchange=exchange, sebi=sebi, dp=dp)
            taxable_keys = set(s["gst_taxable_components"])
            if taxable_keys - components.keys():
                raise ValueError("Unsupported GST component")
            taxable_base = sum((components[k] for k in taxable_keys), Decimal(0))
            gst = _q(taxable_base * Decimal(str(s["gst_rate"])))

        statutory_exchange = stt + exchange + sebi + stamp + gst + dp
        fees_total = brokerage + statutory_exchange
        total_cost = fees_total + slippage_cost
        return {
            "execution_price": float(exec_price),
            "slippage_cost": float(slippage_cost),
            "brokerage_charges": float(brokerage),
            "statutory_and_exchange_charges": float(statutory_exchange),
            "statutory_and_brokerage": float(fees_total),
            "total_cost": float(total_cost),
            "cost_mode": self.cost_mode,
            "promotable_as_verified_net": promotable,
            "warning": range_warn,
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
