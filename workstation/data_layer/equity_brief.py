"""Company disclosures and price evidence for a two-equity research brief."""

import json
from contextlib import nullcontext

from .store import connect


def financial_evidence(db, root, isin):
    with nullcontext(db) if db is not None else connect(root) as conn:
        row = conn.execute(
            "SELECT payload_json FROM reference_configs WHERE key=?",
            [f"fundamentals:{isin}"],
        ).fetchone()
    bundle = json.loads(row[0]) if row else {}
    sections = bundle.get("sections") or {}
    income = sections.get("income_statement") or {}
    history = {}
    if (
        isinstance(income, dict)
        and income.get("time_period") == "quarterly"
        and income.get("type") == "consolidated"
        and income.get("units_in") == "crore"
    ):
        for group in income.get("income_statement") or []:
            for obs in group.get("history") or []:
                if obs.get("period") and isinstance(obs.get("value"), (int, float)):
                    history.setdefault(obs["period"], {})[group["category"]] = obs[
                        "value"
                    ]
    annual = sections.get("annual_income")
    yearly = {}
    if (
        isinstance(annual, dict)
        and annual.get("time_period") == "yearly"
        and annual.get("type") == "consolidated"
        and annual.get("units_in") == "crore"
    ):
        for group in (annual.get("income_statement") or []) + (
            annual.get("full_statement") or []
        ):
            key = group.get("category") or {
                "EPS - Basic": "eps",
                "EPS - Diluted": "diluted_eps",
            }.get(group.get("particular"))
            if not key:
                continue
            for obs in group.get("history") or []:
                if obs.get("period") and isinstance(obs.get("value"), (int, float)):
                    yearly.setdefault(obs["period"], {})[key] = obs["value"]
    raw_ratios = sections.get("key_ratios")
    ratios = (
        {
            r["name"]: r["company_value"]
            for r in raw_ratios
            if r.get("name") and r.get("company_value") is not None
        }
        if isinstance(raw_ratios, list)
        else {}
    )
    return {
        "annual": yearly,
        "isin": isin,
        "quarterly_inr_crore": history,
        "ratios": ratios,
        "retrieved_at": bundle.get("ingested_at"),
        "source": bundle.get("source"),
    }


def price_evidence(closes, returns):
    common = closes.dropna()
    output = {}
    for symbol in common:
        prices = common[symbol]
        output[symbol] = {
            "Price change (%)": round(100 * (prices.iloc[-1] / prices.iloc[0] - 1), 2),
            "Annualised volatility (%)": round(returns[symbol].std() * 252**0.5, 2),
            "Maximum drawdown (%)": round(
                100 * (prices / prices.cummax() - 1).min(), 2
            ),
            "Worst matched interval (%)": round(returns[symbol].min(), 2),
            "Best matched interval (%)": round(returns[symbol].max(), 2),
        }
    return output
