"""Compare observed close-to-close returns for two local NSE equities."""
import re
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from .company_research import get_company_price_history, resolve_company_query


def pair_names(question):
    text = question.strip(" ?.!").lower()
    has_relation = re.search(r"\b(compare|comparison|relation(?:ship)?|correlation|correlate)\b", text)
    separator = r"\s+(?:vs\.?|versus)\s+"
    if has_relation:
        separator = r"\s+(?:vs\.?|versus|and|aur|with)\s+"
    parts = re.split(separator, text)
    if len(parts) != 2:
        return None
    parts[0] = re.sub(r"^.*?\bbetween\s+|^(?:compare|correlate)\s+", "", parts[0])
    parts[1] = re.split(r"\s+\b(?:compare|statistically|statically|relationship|correlation|relation|ka|ke|ki)\b", parts[1])[0]
    return [part.strip() for part in parts] if all(parts) else None


def compare_equities(question, names, *, db, root):
    result = {"intent": "equity_pair", "question": question, "status": "insufficient_data",
              "queried_at_ist": datetime.now(ZoneInfo("Asia/Kolkata")).isoformat(timespec="seconds")}
    series = []
    metadata = []
    for name in names:
        lookup = {"icici": "ICICIBANK", "icici bank": "ICICIBANK", "hdfc": "HDFCBANK", "hdfc bank": "HDFCBANK"}.get(name, name)
        matches = resolve_company_query(lookup, db=db, root=root)["matches"]
        equities = [m for m in matches if m["is_primary_equity"]]
        if not equities:
            return {**result, "answer": f"No NSE equity match for '{name}'. Enter both NSE trading symbols."}
        selected = equities[0]
        if len(equities) > 1 and selected["match_score"] == equities[1]["match_score"]:
            choices = ", ".join(m["symbol"] for m in equities[:5])
            return {**result, "answer": f"Multiple equities match '{name}': {choices}. Enter the exact NSE symbols."}
        bars = get_company_price_history(selected["instrument_id"], max_points=10**7, db=db, root=root)
        symbol = selected["symbol"]
        if not bars.get("chart_series"):
            return {**result, "answer": f"No local daily prices for {symbol}. Download its daily history in F8."}
        frame = pd.DataFrame(bars["chart_series"]).set_index("date")
        if frame.index.has_duplicates:
            return {**result, "answer": f"{symbol} has duplicate daily closes. Reconcile its history before comparison."}
        series.append(frame.close.rename(symbol))
        metadata.append(f"{symbol} ({bars['adjustment']}, {', '.join(bars['sources'])})")
    x, y = [s.name for s in series]
    if x == y:
        return {**result, "answer": "Both names resolve to the same equity. Select two different NSE symbols."}
    closes = pd.concat(series, axis=1).sort_index()
    returns = (100 * closes.where(closes > 0).pct_change(fill_method=None)).replace([np.inf, -np.inf], np.nan).dropna()
    if len(returns) < 3 or (returns.nunique() < 2).any():
        return {**result, "answer": f"{x} vs {y}: {len(returns)} shared return observations. Correlation requires at least three here and variation in both series."}
    r = float(returns[x].corr(returns[y]))
    points = [{"date": d, "x": a, "y": b} for d, a, b in returns.itertuples()]
    plot = {"x_label": f"{x} return (%)", "y_label": f"{y} return (%)", "points": points}
    stats = {"pearson_r": r, "matched_count": len(points), "sources": metadata}
    return {**result, "status": "ok", "answer": f"{x} vs {y}: daily return correlation {r:+.3f} across {len(points):,} matched observations ({points[0]['date']} to {points[-1]['date']}).",
            "result": stats, "charts": {"scatter_by_target": {y: plot}}, "target_analyses": {y: stats},
            "target": y, "lag_days": 0, "alignment": "same session, matching return intervals; no forward-fill"}
