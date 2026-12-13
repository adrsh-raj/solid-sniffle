"""Release-time joins. One input row is one disclosed value, never a backfilled current value."""

import csv
import math
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pandas as pd

IST = ZoneInfo("Asia/Kolkata")
FIELDS = {
    "shares",
    "float_factor",
    "eps_quarter",
    "assets",
    "profit",
    "cash_from_operations",
    "gross_profit",
    "filing_negative_fraction",
    "insider_net_pct",
    "pledge_pct",
    "delivery_pct",
    "group_leader",
    "supplier",
    "sector",
    "crop",
    "rainfall",
    "membership",
}
SIGNALS = [
    "S1 language",
    "S2 quality",
    "S3 surprise",
    "S4 promoter",
    "S6 review",
    "S7 group",
    "S8 supplier",
    "S9 delivery",
]


def ingest(root, path):
    rows = []
    with path.open(encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            key = r["field"]
            when = datetime.fromisoformat(r["available_at"])
            period = date.fromisoformat(r["period"])
            if (
                key not in FIELDS
                or not when.tzinfo
                or not r["source"].startswith("https://")
                or not r["symbol"]
                or not r["unit"]
                or not r["revision"]
            ):
                raise ValueError(
                    "Missing dated source, unit, revision, identifier or offset"
                )
            if key != "membership" and period > when.astimezone(IST).date():
                raise ValueError("Observation after publication")
            val = r["value"].strip()
            if key not in ("sector", "group_leader", "supplier"):
                v = float(val)
                if (
                    not math.isfinite(v)
                    or (key in ("shares", "assets") and v <= 0)
                    or (key == "float_factor" and not 0 < v <= 1)
                    or (key == "membership" and v not in (0, 1))
                ):
                    raise ValueError("Invalid release")
            rows.append(
                (
                    r["symbol"],
                    key,
                    str(period),
                    when.astimezone(UTC).isoformat(),
                    val,
                    r["unit"],
                    r["revision"],
                    r["source"],
                )
            )
    if not rows:
        raise ValueError("Empty release file")
    with closing(sqlite3.connect(root / "vintages.sqlite")) as db, db:
        db.execute(
            "create table if not exists releases(symbol,field,period,available_at,value,unit,revision,source,primary key(symbol,field,period,available_at))"
        )
        for row in rows:
            db.execute("insert or ignore into releases values(?,?,?,?,?,?,?,?)", row)
            if (
                db.execute(
                    "select * from releases where symbol=? and field=? and period=? and available_at=?",
                    row[:4],
                ).fetchone()
                != row
            ):
                raise ValueError("Conflicting release at same instant")
    print(len(rows), "release rows checked")


def load(root):
    path = root / "vintages.sqlite"
    if not path.exists():
        return pd.DataFrame()
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as db:
        return pd.read_sql_query(
            "select * from releases order by period,available_at,symbol,field", db
        )


def known(df, day):
    if df.empty:
        return df
    cutoff = (
        datetime.fromisoformat(str(day) + "T16:00:00+05:30").astimezone(UTC).isoformat()
    )
    return df[(df.available_at <= cutoff) & (df.period <= str(day))].drop_duplicates(
        ["symbol", "field", "period"], keep="last"
    )


def cap_weights(snapshot, day, prices):
    """Prices must be same-session unadjusted closes, supplied by NSE archive."""
    if snapshot.empty:
        return {}
    last = snapshot.drop_duplicates(["symbol", "field"], keep="last")
    table = last.pivot(index="symbol", columns="field", values="value")
    if "membership" not in table or "shares" not in table:
        return {}
    table = table.loc[table.membership.astype(float) == 1]
    if len(table) != 50:
        return {}
    caps = {}
    for s, r in table.iterrows():
        factor = 1 if str(day) < "2009-06-26" else float(r.get("float_factor", 0))
        cap = float(prices.get(s, 0)) * float(r.shares) * factor
        if not math.isfinite(cap) or cap <= 0:
            return {}
        caps[s] = cap
    return {s: 100 * v / sum(caps.values()) for s, v in caps.items()}


def signals(df, day, prices, events):
    """Compute only on released values. Missing exposures contribute zero after centring."""
    out = pd.DataFrame(index=prices.columns, columns=SIGNALS, dtype=float)
    for s, start, end, sign in events:
        if start <= day < end and s in out.index:
            out.loc[s, "S6 review"] = sign
    for s, group in known(df, day).groupby("symbol") if not df.empty else []:
        if s not in out.index:
            continue
        values = {k: g for k, g in group.groupby("field") if g.unit.nunique() == 1}
        for key, column in [("supplier", "S8 supplier"), ("group_leader", "S7 group")]:
            if key in values:
                other = values[key].value.iloc[-1]
                if other in prices and other != s:
                    out.loc[s, column] = (
                        prices[other].iloc[-1] / prices[other].iloc[-6] - 1
                    )
        if "filing_negative_fraction" in values:
            out.loc[s, "S1 language"] = (
                -values["filing_negative_fraction"].value.astype(float).diff().iloc[-1]
            )
        metrics = ["assets", "profit", "cash_from_operations", "gross_profit"]
        if all(k in values for k in metrics):
            latest = [values[k].iloc[-1] for k in metrics]
            if len({(r.period, r.unit) for r in latest}) == 1:
                assets, profit, cash, gross = [float(r.value) for r in latest]
                out.loc[s, "S2 quality"] = (gross - profit + cash) / assets
        if "eps_quarter" in values:
            e = values["eps_quarter"]
            idx = pd.PeriodIndex(e.period, freq="Q")
            if (
                idx.is_unique
                and len(idx) >= 13
                and idx[-1].ordinal - idx[-13].ordinal == 12
            ):
                changes = e.value.astype(float).diff(4)
                scale = changes.iloc[-9:-1].std()
                if scale > 0:
                    out.loc[s, "S3 surprise"] = changes.iloc[-1] / scale
        if "insider_net_pct" in values:
            flow = values["insider_net_pct"]
            recent = flow[
                pd.to_datetime(flow.period) >= pd.Timestamp(day) - pd.Timedelta(days=30)
            ]
            if len(recent):
                pledge = (
                    values["pledge_pct"].value.astype(float).diff().iloc[-1]
                    if "pledge_pct" in values and len(values["pledge_pct"]) >= 2
                    else 0
                )
                out.loc[s, "S4 promoter"] = recent.value.astype(float).sum() - pledge
        if "delivery_pct" in values:
            vals = values["delivery_pct"]
            y = vals.value.astype(float).tail(21)
            if (
                len(y) == 21
                and y.iloc[:-1].std() > 0
                and vals.period.iloc[-1] in prices.index[-2:]
            ):
                out.loc[s, "S9 delivery"] = (y.iloc[-1] - y.iloc[:-1].mean()) / y.iloc[
                    :-1
                ].std()
    coverage = out.count().to_dict()
    out["S6 review"] = out["S6 review"].fillna(0)
    z = (out - out.mean()) / out.std().replace(0, float("nan"))
    return z.clip(-3, 3).fillna(0), coverage


def review_events(root):
    from .nse_evidence import calendar

    dates = {r["event_date"]: r for r in calendar(root, symbols=True)}
    if not dates:
        return []
    rows = []
    with (root / "focus_sources" / "m.csv").open() as f:
        for r in csv.DictReader(f):
            for k, sign in [("valid_from", 1), ("valid_to", -1)]:
                if r[k] in dates and r["symbol"] in dates[r[k]]["mentions"]:
                    rows.append(
                        (r["symbol"], dates[r[k]]["available_at"][:10], r[k], sign)
                    )
    return rows
