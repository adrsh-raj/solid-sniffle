"""Capital-constrained development replay. No access to broker or trial outcomes."""

import argparse
import fcntl
import hashlib
import json
import math
import sqlite3
import uuid
from collections import Counter
from contextlib import closing
from pathlib import Path

import numpy as np
import pandas as pd
from fastapi import APIRouter, HTTPException

from . import data
from . import discovery as d

router = APIRouter(prefix="/api/portfolio")
MIN_HISTORY = 30


def read_db(name):
    db = sqlite3.connect(
        (Path(data.ROOT) / name).resolve().as_uri() + "?mode=ro", uri=True
    )
    db.row_factory = sqlite3.Row
    return db


def dated_features(base, bars, last, extra):
    parts = [base] if not base.empty else []
    if (Path(data.ROOT) / "daily.sqlite").exists():
        with closing(read_db("daily.sqlite")) as db:
            rows = pd.read_sql_query(
                "select iid instrument_id,symbol,sector,margin fundamental,flow macro,received available_at,day from factors where day<=?",
                db,
                params=[last],
            )
        if not rows.empty:
            ids = bars.reset_index()[["symbol", "instrument_id"]].drop_duplicates()
            rows = rows.merge(ids)
            rows["known"] = d.parse_ist_timestamp_series(rows.available_at)
            rows = rows.loc[rows.known.dt.strftime("%Y-%m-%d") >= rows.day].copy()
            rows["source"] = "daily.sqlite/factors"
            parts.append(rows.drop(columns=["instrument_id", "day"]))
    if extra:
        parts.append(d.read_features(Path(extra).read_bytes()))
    if not parts:
        return pd.DataFrame()
    f = pd.concat(parts, ignore_index=True)
    f = f[
        f.symbol.isin(bars.index.get_level_values("symbol").unique())
        & (f.known <= pd.Timestamp(last + " 16:00", tz="Asia/Kolkata"))
    ].sort_values(["known", "symbol"])
    if f.duplicated(["symbol", "known"]).any():
        raise ValueError(
            "Resolve duplicate feature snapshots by symbol and release time"
        )
    # Independent release streams. Never backfill an earlier release.
    for col in ("fundamental", "macro", "sector"):
        f[col] = f.groupby("symbol")[col].ffill()
    return f.reset_index(drop=True)


def coverage(features, cfg):
    counts = {
        c: 0 if features.empty else int(features.dropna(subset=[c]).symbol.nunique())
        for c in ("sector", "fundamental", "macro")
    }
    missing = [
        e
        for e, c in zip(d.ENGINES[2:6], ["sector", "sector", "fundamental", "macro"])
        if not counts[c]
    ]
    specs = list(d.variants(cfg.engines, cfg.combinations))
    return {
        "symbols_with_releases": counts,
        "missing_inputs": missing,
        "source_variants": len(specs),
        "source_variants_blocked_by_missing_inputs": sum(
            bool(set(s) & set(missing)) for _, s, _ in specs
        ),
    }


def candidates(prices, volume, allowed, features, day, nav, slots, h):
    p = prices.reindex(columns=sorted(allowed)).dropna(axis=1)
    if p.shape[1] < slots:
        return [], "thin universe", []
    available = features
    if not features.empty:
        available = features.loc[
            (features.known <= pd.Timestamp(day + " 16:00", tz="Asia/Kolkata"))
            & features.symbol.isin(p.columns)
        ].drop_duplicates("symbol", keep="last")
    # A release stream can begin before any peer labels exist.
    has_peers = not available.empty and available.sector.notna().any()
    raw, regime, sectors, _ = d.scores(
        p, allowed, available if has_peers else pd.DataFrame(), day, []
    )
    if not available.empty and not has_peers:
        f = available.set_index("symbol").reindex(p.columns)
        raw["Fundamental factors"] = f.fundamental
        raw["Macro regimes"] = raw["Momentum"] * f.macro
    ret = p.pct_change(fill_method=None).iloc[1:]
    market = ret.mean(axis=1)
    sigma = ret.std()
    # Subtract market sensitivity before measuring short-term mean reversion.
    beta = ret.apply(lambda r: r.cov(market)) / max(market.var(), 1e-12)
    residual = ret - market.to_numpy()[:, None] * beta.to_numpy()[None, :]
    factors = {
        "risk-adjusted trend": raw["Momentum"] / sigma,
        "residual reversal": -residual.tail(5).sum() / residual.std(),
        "low risk": -sigma,
    }
    for key in d.ENGINES[2:6]:
        if (
            key in raw
            and raw[key].nunique() > 1
            and raw[key].count() >= max(slots, math.ceil(0.8 * p.shape[1]))
        ):
            factors[key] = raw[key]
    matrix = pd.DataFrame(factors).replace([np.inf, -np.inf], np.nan)
    # Missing optional inputs contribute the neutral percentile.
    ranks = matrix.rank(pct=True).fillna(0.5).mean(axis=1)
    turnover = (p * volume.reindex_like(p)).median()
    orders = []
    groups = Counter()
    for symbol in ranks.sort_values(ascending=False, kind="stable").index:
        risk = 2 * sigma[symbol] * math.sqrt(h)
        if not math.isfinite(risk) or risk <= 0 or not math.isfinite(turnover[symbol]):
            continue
        sector = sectors.get(symbol)
        if sector and groups[sector] >= math.ceil(0.3 * slots):
            continue
        budget = min(0.98 * nav / slots, 0.005 * nav / risk, 0.001 * turnover[symbol])
        price = float(p[symbol].iloc[-1])
        qty = int(budget / price)
        if qty < 1:
            continue
        orders.append(
            {
                "symbol": symbol,
                "sector": sector,
                "qty": qty,
                "price": price,
                "budget": float(budget),
                "signal": day,
            }
        )
        groups[sector] += 1
        if len(orders) == slots:
            break
    return orders, regime, list(factors)


def charge(fee, side, order, price, day):
    return float(
        fee.estimate_cost(
            side=side, quantity=order["qty"], price=price, trade_date=day
        )["total_cost"]
    )


def gate(orders, regime, history, fee, slots):
    audit = {"samples": len(history), "regime": regime}
    if len(orders) < slots:
        return "insufficient candidates", audit
    if regime != "positive breadth":
        return "weak breadth", audit
    if len(history) < MIN_HISTORY:
        return "warming up", audit
    edge = float(
        np.mean(history) - 1.645 * np.std(history, ddof=1) / math.sqrt(len(history))
    )
    # Keep a small order with a high flat fee from hiding in a large basket.
    costs = [
        sum(charge(fee, side, o, o["price"], o["signal"]) for side in ("BUY", "SELL"))
        / (o["price"] * o["qty"])
        for o in orders
    ]
    hurdle = max(costs) + 0.0005
    audit.update(edge_pct=100 * edge, hurdle_pct=100 * hurdle)
    return ("enter" if edge > hurdle else "edge below costs"), audit


def initial(capital):
    return {
        "cash": capital,
        "peak": capital,
        "nav": capital,
        "holdings": [],
        "pending": [],
        "shadow": [],
        "history": {},
        "costs": 0.0,
        "closed": 0,
        "missed": 0,
        "invalid_cohorts": 0,
        "decisions": {},
        "lag": None,
    }


def session(s, i, inputs, config):
    days, start, close, bars, members, features, fee, _ = inputs
    day = days[i]
    h, slots = config["horizon"], config["positions"]
    trades = []

    def price(o, field):
        key = (day, o["symbol"])
        if key not in bars.index:
            return None
        b = bars.loc[key]
        v = float(b[field])
        if not math.isfinite(v) or v <= 0:
            return None
        # Ex-post feasibility veto only. No resizing or reuse of rejected orders.
        if not (math.isfinite(b.volume) and b.volume >= o["qty"]):
            return None
        return v

    # Fixed quantities at decision close. Never size using future volume or closing prices.
    for o in s["shadow"]:
        if "entry" not in o:
            p = price(o, "open")
            o["entry"] = p if p and p <= o["price"] * 1.01 else None
    for o in s["pending"]:
        p = price(o, "open")
        if not p or p > o["price"] * 1.01:
            s["missed"] += 1
            continue
        cost = charge(fee, "BUY", o, p, day)
        debit = p * o["qty"] + cost
        if debit > s["cash"]:
            s["missed"] += 1
            continue
        s["cash"] -= debit
        s["costs"] += cost
        s["holdings"].append(dict(o, entry=p, entry_day=day, buy_cost=cost, mark=p))
    s["pending"] = []
    stale = 0
    for o in s["holdings"][:]:
        p = price(o, "close")
        if not p:
            stale += 1
            continue
        o["mark"] = p
        if i >= o["due"]:
            cost = charge(fee, "SELL", o, p, day)
            s["cash"] += p * o["qty"] - cost
            s["costs"] += cost
            s["closed"] += 1
            s["holdings"].remove(o)
            trades.append(
                dict(
                    o,
                    exit=p,
                    exit_day=day,
                    sell_cost=cost,
                    net=(p - o["entry"]) * o["qty"] - cost - o["buy_cost"],
                )
            )
    nav = s["cash"] + sum(o["qty"] * o["mark"] for o in s["holdings"])
    s["nav"] = nav
    s["peak"] = max(s["peak"], nav)
    audit = {}
    if (i - start) % h == 0:
        if s["lag"]:
            key, val = s["lag"]
            s["history"][key] = (s["history"].get(key, []) + [val])[-60:]
            s["lag"] = None
        # Today's matured cohort is embargoed until the next rebalance.
        if s["shadow"]:
            basket = [o for o in s["shadow"] if o["entry"]]
            exits = [price(o, "close") for o in basket]
            if basket and all(exits):
                basis = sum(o["qty"] * o["entry"] for o in basket)
                s["lag"] = [
                    s["key"],
                    sum(o["qty"] * p for o, p in zip(basket, exits)) / basis - 1,
                ]
            else:
                s["invalid_cohorts"] += 1
            s["shadow"] = []
        if i + h < len(days):
            window = close.iloc[i - config["lookback"] : i + 1]
            vol = bars.loc[
                (slice(window.index[0], day), slice(None)), "volume"
            ].unstack()
            orders, regime, factors = candidates(
                window, vol, members[day], features, day, nav, slots, h
            )
            if features.attrs.get("macro") and "Macro regimes" not in factors:
                direction = features.attrs["macro"].get(day)
                if direction is not None:
                    factors.append(
                        "Scheduled USD index "
                        + ("rising" if direction > 0 else "flat/down")
                    )
            key = "|".join([regime, *factors])
            reason, audit = gate(orders, regime, s["history"].get(key, []), fee, slots)
            if s["holdings"]:
                reason = "unresolved exit"
            if nav <= 0:
                reason = "capital exhausted"
            s["key"] = key
            if len(orders) == slots:
                s["shadow"] = [o.copy() for o in orders]
            if reason == "enter":
                s["pending"] = [dict(o, due=i + h) for o in orders]
            audit.update(reason=reason, factors=factors)
            s["decisions"][reason] = s["decisions"].get(reason, 0) + 1
    return dict(
        day=day,
        nav=nav,
        cash=s["cash"],
        drawdown=100 * (nav / s["peak"] - 1),
        positions=len(s["holdings"]),
        stale=stale,
        **audit,
    ), trades


def scheduled_macro(days):
    """Optional reconstructed timing, never certified point-in-time vintages."""
    with data.database() as db:
        rows = db.execute(
            """
          SELECT observation_date, value, available_at, published_at, first_seen_at
          FROM macro_observations WHERE series_id='DXY'
          AND quality_disposition='VALID' AND release_evidence LIKE 'repaired_schedule:%'
          AND observation_date<=? ORDER BY observation_date
        """,
            [days[-1]],
        ).df()
    if rows.empty or rows.observation_date.duplicated().any():
        raise ValueError("Need unique scheduled DXY releases")
    stamps = pd.concat(
        [
            d.parse_ist_timestamp_series(rows[c])
            for c in ("available_at", "published_at", "first_seen_at")
        ],
        axis=1,
    )
    if stamps.isna().any().any():
        raise ValueError("Missing dollar-index release time")
    known = stamps.max(axis=1)
    values = pd.to_numeric(rows.value, errors="raise")
    if (
        not known.is_monotonic_increasing
        or not (values.gt(0) & np.isfinite(values)).all()
    ):
        raise ValueError("Inconsistent dollar-index history")
    signal = pd.Series(np.sign(values.diff(20)).values, index=known)
    signal = signal[~signal.index.duplicated(keep="last")]
    cutoff = pd.to_datetime(days).tz_localize("Asia/Kolkata") + pd.Timedelta(hours=16)
    aligned = signal.reindex(cutoff, method="ffill", tolerance=pd.Timedelta(days=7))
    return {day: int(v) for day, v in zip(days, aligned) if pd.notna(v)}


def prepare(source, extra, scheduled=False):
    with closing(read_db("discovery.sqlite")) as db:
        info = d.job(db, source)
    cfg = d.Scan(**info["config"])
    if info["state"] != "complete" or cfg.mode != "assumed_current":
        raise ValueError("Choose a completed assumed_current development scan")
    days, start, close, bars, members, f, fee, revision = d.inputs(cfg)
    if revision != info["revision"]:
        raise ValueError(
            "Source inputs changed. Keep the original snapshot and use --features for additional releases."
        )
    bars = bars.sort_index()
    features = dated_features(f, bars, days[-1], extra)
    features.attrs["macro"] = scheduled_macro(days) if scheduled else {}
    if scheduled and not features.attrs["macro"]:
        raise ValueError("No usable scheduled dollar index observations")
    digest = hashlib.sha256(
        json.dumps(features.attrs["macro"]).encode()
        + revision.encode()
        + Path(__file__).read_bytes()
        + features.to_csv(index=False).encode()
    ).hexdigest()
    return (days, start, close, bars, members, features, fee, digest), cfg


def open_store():
    db = sqlite3.connect(Path(data.ROOT) / "portfolio.sqlite", timeout=20)
    db.row_factory = sqlite3.Row
    db.executescript("""
    CREATE TABLE IF NOT EXISTS portfolios(id TEXT PRIMARY KEY,source TEXT,config TEXT,revision TEXT,done INTEGER,total INTEGER,checkpoint TEXT);
    CREATE TABLE IF NOT EXISTS sessions(run TEXT,day TEXT,payload TEXT,trades TEXT,PRIMARY KEY(run,day));
    """)
    return db


def encode(x):
    return json.dumps(x, allow_nan=False)


def summary(row):
    s = json.loads(row["checkpoint"])
    c = json.loads(row["config"])
    return dict(
        id=row["id"],
        source=row["source"],
        done=row["done"],
        total=row["total"],
        capital=c["capital"],
        positions=c["positions"],
        scheduled_macro=c.get("scheduled", False),
        horizon=c["horizon"],
        lookback=c["lookback"],
        net_pct=100 * (s["nav"] / c["capital"] - 1),
        **{
            k: s[k]
            for k in (
                "nav",
                "cash",
                "costs",
                "closed",
                "missed",
                "decisions",
                "invalid_cohorts",
                "holdings",
            )
        },
    )


@router.get("")
def index():
    sources = []
    runs = []
    if (Path(data.ROOT) / "discovery.sqlite").exists():
        with closing(read_db("discovery.sqlite")) as db:
            sources = [
                {
                    "id": r["id"],
                    "sessions": r["done"],
                    "basket": json.loads(r["config"]).get("constituents"),
                }
                for r in db.execute(
                    "SELECT * FROM scans WHERE state='complete' ORDER BY rowid DESC"
                )
                if json.loads(r["config"]).get("mode") == "assumed_current"
            ]
    if (Path(data.ROOT) / "portfolio.sqlite").exists():
        with closing(read_db("portfolio.sqlite")) as db:
            runs = [
                summary(r)
                for r in db.execute("SELECT * FROM portfolios ORDER BY rowid DESC")
            ]
    return {"sources": sources, "runs": runs}


@router.get("/{rid}")
def report(rid: str):
    if not (Path(data.ROOT) / "portfolio.sqlite").exists():
        raise HTTPException(404, "No portfolios")
    with closing(read_db("portfolio.sqlite")) as db:
        db.execute("BEGIN")
        r = db.execute("SELECT * FROM portfolios WHERE id=?", [rid]).fetchone()
        if not r:
            raise HTTPException(404, "Unknown portfolio")
        daily = []
        trades = []
        for row in db.execute(
            "SELECT payload,trades FROM sessions WHERE run=? ORDER BY day", [rid]
        ):
            daily.append(json.loads(row[0]))
            trades.extend(json.loads(row[1]))
        return dict(
            **summary(r),
            daily=daily,
            trades=trades,
            max_dd=min((x["drawdown"] for x in daily), default=0),
            stale_sessions=sum(bool(x["stale"]) for x in daily),
            revision=r["revision"],
        )


def advance(db, rid, inputs, config):
    row = db.execute("SELECT * FROM portfolios WHERE id=?", [rid]).fetchone()
    if row["revision"] != inputs[-1]:
        raise ValueError("Data, features or code changed. Use a new portfolio.")
    s = json.loads(row["checkpoint"])
    for n in range(row["done"], row["total"]):
        daily, trades = session(s, inputs[1] + n, inputs, config)
        with db:
            db.execute(
                "INSERT INTO sessions VALUES(?,?,?,?)",
                [rid, daily["day"], encode(daily), encode(trades)],
            )
            db.execute(
                "UPDATE portfolios SET done=?,checkpoint=? WHERE id=? AND done=?",
                [n + 1, encode(s), rid, n],
            )
        pct = (n + 1) / row["total"]
        print(
            f"\r{'|/-+'[n % 4]} [{'#' * int(24 * pct):24}] {pct:.1%} {n + 1}/{row['total']} · NAV ₹{s['nav']:,.2f}",
            end="",
            flush=True,
        )
    print()


def main():
    parser = argparse.ArgumentParser(
        description="Exploratory portfolio · current fees assumed · plan only unless --run"
    )
    choice = parser.add_mutually_exclusive_group(required=True)
    for key in ("source", "resume", "show"):
        choice.add_argument("--" + key)
    choice.add_argument("--list", action="store_true")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--plan", action="store_true")
    action.add_argument("--run", action="store_true")
    parser.add_argument("--capital", type=float)
    parser.add_argument("--positions", type=int, choices=range(2, 51))
    parser.add_argument("--features")
    parser.add_argument(
        "--scheduled-macro",
        action="store_true",
        help="Condition on scheduled USD index trend. Revised history risk.",
    )
    args = parser.parse_args()
    if args.list:
        print(json.dumps(index(), indent=2))
        return
    if args.show:
        out = report(args.show)
        out.pop("daily")
        out["last_trades"] = out.pop("trades")[-5:]
        print(json.dumps(out, indent=2))
        return
    if args.resume:
        if args.scheduled_macro or any(
            v is not None for v in (args.capital, args.positions, args.features)
        ):
            parser.error("Resume uses saved settings")
        with closing(read_db("portfolio.sqlite")) as db:
            row = db.execute(
                "SELECT * FROM portfolios WHERE id=?", [args.resume]
            ).fetchone()
            if not row:
                parser.error("Unknown portfolio")
            config = json.loads(row["config"])
            args.source = row["source"]
    else:
        capital = 1000000 if args.capital is None else args.capital
        if not 0 < capital <= 1e12:
            parser.error("Invalid capital")
        config = {
            "scheduled": args.scheduled_macro,
            "capital": capital,
            "positions": args.positions or 10,
            "features": str(Path(args.features).resolve()) if args.features else None,
        }
    inputs, cfg = prepare(args.source, config["features"], config["scheduled"])
    days, start, _, _, _, features, _, revision = inputs
    config.update(lookback=cfg.lookback, horizon=cfg.horizon)
    print(
        "EXPLORATORY · assumed fees · adjustment and snapshot survivorship risk · separate account, no broker"
    )
    print(
        json.dumps(
            dict(
                **config,
                scheduled_macro_sessions=sum(
                    day in features.attrs["macro"] for day in days[start:]
                ),
                first=days[start],
                last=days[-1],
                revision=revision,
                **coverage(features, cfg),
            ),
            indent=2,
        )
    )
    if not args.run:
        print("Plan only. No trading simulation.")
        return
    rid = args.resume or uuid.uuid4().hex
    with closing(open_store()) as db:
        if not args.resume:
            with db:
                db.execute(
                    "INSERT INTO portfolios VALUES(?,?,?,?,?,?,?)",
                    [
                        rid,
                        args.source,
                        encode(config),
                        revision,
                        0,
                        len(days) - start,
                        encode(initial(config["capital"])),
                    ],
                )
        print(
            "Resume: bash start-quantdesk.sh portfolio --resume",
            rid,
            "--run",
            flush=True,
        )
        with (Path(data.ROOT) / ("portfolio-" + uuid.UUID(rid).hex + ".lock")).open(
            "a"
        ) as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            advance(db, rid, inputs, config)
    out = report(rid)
    out.pop("daily")
    out.pop("trades")
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nPaused at last committed session.")
    except (ValueError, sqlite3.Error, OSError, HTTPException) as exc:
        raise SystemExit(str(exc)) from exc
