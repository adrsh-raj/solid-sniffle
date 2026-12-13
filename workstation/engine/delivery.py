"""Dated NSE cash delivery tariff for the standard capped Upstox plan."""

import hashlib
import json
import math
from datetime import date
from pathlib import Path

from .costs import IndiaCostModel

TARIFF = "https://upstox.com/brokerage-charges/"
NOTICE = "https://upstox.com/announcements/updates/revision-in-transaction-charges-from-1-october-2024/"
CONTRACT = "https://assets.upstox.com/website/forms/individual-account-opening-form.pdf#page=17"
CAP = "https://upstox.com/help-center/t-264072/"
# Combined exchange/IPFT, not two independent levies. These ranges alone do
# not establish an account's historical brokerage or depository tariff.
EXCHANGE = [("2024-10-01", "2026-02-28", 0.297), ("2026-03-01", "2026-12-12", 0.307)]
CURRENT = {
    "version": "upstox-standard-nse-20261209",
    "effective_from": "2026-12-09",
    "effective_to": "2026-12-12",
    "basis": "Upstox standard capped plan, DP4A calibration date and published tariff; per order, DP per scrip/day",
    "source_reference": TARIFF,
    "references": [
        TARIFF,
        CONTRACT,
        CAP,
        "https://api.upstox.com/v2/charges/brokerage",
    ],
    "brokerage_bps": 250,
    "brokerage_max_inr": 20,
    "brokerage_flat_inr": 0,
    "stt_buy_bps": 10,
    "stt_sell_bps": 10,
    "stamp_buy_bps": 1.5,
    "sebi_bps": 0.01,
    "exchange_txn_bps": 0.307,
    "gst_rate": 0.18,
    "dp_sell_inr": 20,
    "gst_taxable_components": ["brokerage", "exchange", "dp"],
    "classification": "delivery",
    "segment": "NSE_EQ",
    "exchange": "NSE",
    "verification_status": "VERIFIED",
}
# Only add reviewed manifest hashes in source control after inspecting originals.
REVIEWED = {}


def schedules():
    rows = [dict(CURRENT)]
    for name, digest in REVIEWED.items():
        raw = Path(__file__).with_name(name).read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError("Tariff evidence hash mismatch")
        rows.extend(json.loads(raw))
    for row in rows:
        if (
            set(CURRENT) - row.keys()
            or row["verification_status"] != "VERIFIED"
            or not row["references"]
            or not row["source_reference"].startswith("https://")
        ):
            raise ValueError("Incomplete tariff evidence")
        for key, default in CURRENT.items():
            if isinstance(default, (float, int)) and not (
                math.isfinite(row[key]) and row[key] >= 0
            ):
                raise ValueError("Invalid tariff component")
        if (
            row["classification"] != "delivery"
            or row["segment"] != "NSE_EQ"
            or row["exchange"] != "NSE"
            or date.fromisoformat(row["effective_from"])
            > date.fromisoformat(row["effective_to"])
        ):
            raise ValueError("Invalid delivery tariff range or market")
    if len({r["version"] for r in rows}) != len(rows):
        raise ValueError("Duplicate fee version")
    return rows


def select(day, rows):
    key = date.fromisoformat(str(day)[:10]).isoformat()
    found = [r for r in rows if r["effective_from"] <= key <= r["effective_to"]]
    if len(found) != 1:
        raise ValueError(
            f"Expected one verified Upstox delivery tariff on {key}, found {len(found)}."
        )
    return found[0]


def coverage(days, rows):
    missing = []
    for d in sorted(set(days)):
        try:
            select(d, rows)
        except ValueError:
            missing.append(d)
    if missing:
        raise ValueError(
            f"VERIFIED_HISTORICAL blocked for {len(missing)} sessions ({missing[0]} … {missing[-1]}). Missing or overlapping dated brokerage, DP or statutory evidence. Available: "
            + ", ".join(r["effective_from"] + " to " + r["effective_to"] for r in rows)
        )


class DatedDelivery:
    schedule_name = "india_delivery"
    cost_mode = "VERIFIED_HISTORICAL"
    verification_status = "VERIFIED"

    def __init__(self, days, **options):
        rows = schedules()
        days = sorted({str(day)[:10] for day in days})
        if not days:
            raise ValueError("Trade dates required")
        coverage(days, rows)
        self.models = {}
        for day in days:
            row = select(day, rows)
            k = row["version"]
            if k not in self.models:
                self.models[k] = IndiaCostModel(
                    "india_delivery",
                    custom_schedule=row,
                    cost_mode=self.cost_mode,
                    **options,
                )
        self.rows = rows
        self.version = ",".join(self.models)
        self.basis = " | ".join(m.basis for m in self.models.values())
        m = next(iter(self.models.values()))
        self.schedule = m.schedule
        self.cost_stress = m.cost_stress
        self.slippage_model = m.slippage_model

    def estimate_cost(self, **kw):
        row = select(kw.get("trade_date"), self.rows)
        result = self.models[row["version"]].estimate_cost(**kw)
        result["version"] = row["version"]
        return result


def equity_snapshot(meta):
    if meta.get("segment") == "NSE_EQ":
        return True
    return (
        meta.get("provider") == "upstox_market_store"
        and bool(meta.get("instrument_ids"))
        and all(str(k).startswith("NSE_EQ|") for k in meta["instrument_ids"])
    )


def coverage_windows(first, last):
    """Inclusive calendar intervals. Does not load bars, simulate or infer rates."""
    from datetime import timedelta

    if first > last:
        raise ValueError("End date precedes start")
    rows = schedules()
    boundaries = {first}
    for a, b in [
        (date.fromisoformat(r["effective_from"]), date.fromisoformat(r["effective_to"]))
        for r in rows
    ] + [(date.fromisoformat(a), date.fromisoformat(b)) for a, b, _ in EXCHANGE]:
        if first < a <= last:
            boundaries.add(a)
        if first <= b < last:
            boundaries.add(b + timedelta(days=1))
    points = sorted(boundaries)
    result = []
    for i, start in enumerate(points):
        finish = points[i + 1] - timedelta(days=1) if i + 1 < len(points) else last
        key = start.isoformat()
        matches = [r for r in rows if r["effective_from"] <= key <= r["effective_to"]]
        rate = next((v for a, b, v in EXCHANGE if a <= key <= b), None)
        verified = len(matches) == 1
        result.append(
            {
                "first": key,
                "last": finish.isoformat(),
                "exchange_bps": matches[0]["exchange_txn_bps"] if verified else rate,
                "status": "verified"
                if verified
                else ("overlap" if matches else "incomplete"),
                "evidence": matches[0]["version"]
                if verified
                else (
                    "Exchange rate only. Full DP, plan, IPFT and tax evidence required."
                    if rate
                    else "Missing dated tariff and statutory evidence."
                ),
            }
        )
    return result


class AssumedDelivery(IndiaCostModel):
    """Pinned retail delivery scenario. It cannot certify a historical period."""

    def __init__(self, slip_bps):
        scenario = {
            **CURRENT,
            "version": "assumed-upstox-flat-20261213",
            "verification_status": "ASSUMED_CURRENT",
            "basis": "Published standard Upstox NSE delivery fees held constant across dates. Independent orders, not account charges.",
            "effective_from": "2016-01-01",
            "effective_to": None,
            "brokerage_bps": 0,
            "brokerage_flat_inr": 20,
        }
        super().__init__(
            "india_delivery",
            custom_schedule=scenario,
            cost_mode="USER_CONFIGURED",
            slippage_model="fixed_bps",
            slippage_bps=slip_bps,
        )

    def estimate_cost(self, **kw):
        result = super().estimate_cost(**kw)
        return {
            **result,
            "version": self.version,
            "warning": self.basis,
            "tariff_url": TARIFF,
            "assumption": "assumed_current",
            "promotable_as_verified_net": False,
        }
