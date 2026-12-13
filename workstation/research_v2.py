"""Opt-in, development-only research on the reconstructed roster. Never sends orders."""

import argparse
import hashlib
import json
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd
from scipy.optimize import minimize
from scipy.stats import spearmanr

from . import data
from .data_layer import vintages
from .data_layer.nse_evidence import levels
from .engine.delivery import AssumedDelivery
from .validation.statistics import deflated_sharpe_ratio

START = "2016-01-01"
END = "2024-09-30"
H = 5
FAMILIES = [
    "S5 residual momentum",
    "S5 volume-conditioned reversal",
    "S10 overnight minus intraday",
]


def features(close, opening, volume, market):
    """Use only the window supplied through the decision close."""
    ret = close.pct_change(fill_method=None).iloc[1:]
    m = market.pct_change(fill_method=None).iloc[1:]
    beta = ret.apply(lambda x: x.cov(m)) / max(m.var(), 1e-10)
    residual = ret.sub(np.outer(m, beta))
    shock = volume.iloc[-1] / volume.iloc[:-1].tail(20).median()
    gap = opening / close.shift() - 1
    intra = close / opening - 1
    x = pd.concat(
        [
            residual.iloc[:-5].sum() / residual.std(),
            -residual.tail(5).sum() * shock.clip(0, 3),
            (gap - intra).tail(20).mean(),
        ],
        axis=1,
    )
    x.columns = FAMILIES
    z = (x - x.mean()) / x.std().replace(0, np.nan)
    return z.clip(-3, 3).dropna(), beta, ret


def combine(history, x, i):
    # An entire extra horizon separates training labels from the decision.
    training = [a for a in history if a[0] + H <= i][-126:]
    if len(training) < 20:
        return None
    a = np.vstack([t[1] for t in training])
    y = np.concatenate([t[2] for t in training])
    coeff = np.linalg.solve(a.T @ a + 20 * np.eye(a.shape[1]), a.T @ y)
    return (x @ coeff) * len(training) / (len(training) + 30)


def allocation(alpha, ret, costs, caps, drawdown):
    if drawdown >= 0.10:
        return np.zeros(len(alpha))
    cov = ret.cov().to_numpy() * H
    cov = 0.7 * cov + 0.3 * np.diag(cov.diagonal())
    limit = 0.49 if drawdown >= 0.05 else 0.98
    # Long-only, cash permitted, conservative no-trade band.
    edge = alpha - costs
    bounds = [
        (0, min(0.15, c) if e >= 3 * k else 0) for e, k, c in zip(edge, costs, caps)
    ]
    if not any(b[1] for b in bounds):
        return np.zeros(len(alpha))
    res = minimize(
        lambda w: float(4 * w @ cov @ w - edge @ w),
        np.zeros(len(alpha)),
        method="SLSQP",
        bounds=bounds,
        constraints=[{"type": "ineq", "fun": lambda w: limit - w.sum()}],
        options={"ftol": 1e-10},
    )
    if not res.success:
        raise ValueError(res.message)
    vol = np.sqrt(max(0, res.x @ cov @ res.x) * 252 / H)
    return res.x * min(1, 0.12 / max(vol, 1e-8))


def expense(fee, side, q, p, day, sigma, adv):
    charges = fee.estimate_cost(
        side=side, price=float(p), quantity=int(q), trade_date=str(day)
    )["total_cost"]
    return float(charges) + q * p * 0.5 * sigma * np.sqrt(q * p / adv)


def diagnostic(ic):
    x = np.asarray(ic)
    if len(x) < 20:
        return {"state": "RESEARCH", "n": len(x)}
    r = x - x.mean()
    v = r @ r / len(x) + sum(
        2 * (1 - k / 5) * (r[k:] @ r[:-k]) / len(x) for k in range(1, 5)
    )
    t = x.mean() / np.sqrt(max(v, 1e-12) / len(x))
    s = 0
    for val in x[20:]:
        s = min(0, s + val - x[:20].mean() + 0.25 * x[:20].std())
    bad = len(x) > 20 and (s < -5 * x[:20].std() or x[-26:].mean() < 0)
    return {
        "state": "PROBATION" if bad else "RESEARCH",
        "n": len(x),
        "ic": float(x.mean()),
        "nw_t": float(t),
        "cusum": float(s),
    }


def replay(frame, mask, benchmark, save, capital=1000000, *, releases=None, events=()):
    """Five-session disjoint cohorts. A missing exit stops the trial."""
    price, op, volume = [
        frame.pivot(index="day", columns="symbol", values=k).sort_index()
        for k in ("closing", "opening", "volume")
    ]
    dates = price.index
    m = benchmark.reindex(dates)
    if m.isna().any():
        raise ValueError("Incomplete TRI benchmark")
    history = []
    ic = []
    nav = peak = float(capital)
    fees = AssumedDelivery(5)
    daily = []
    for i in range(60, len(dates) - H, H):
        day = dates[i]
        window = slice(i - 60, i + 1)
        allowed = mask[day]
        p = price.iloc[window].reindex(columns=sorted(allowed)).dropna(axis=1)
        p = p.loc[:, (p > 0).all()]
        vol = volume.iloc[window][p.columns]
        names = p.columns[(vol > 0).all() & (op.iloc[window][p.columns] > 0).all()]
        x, beta, ret = features(
            p[names], op.iloc[window][names], vol[names], m.iloc[window]
        )
        names = x.index
        extras, counts = vintages.signals(
            releases if releases is not None else pd.DataFrame(), day, p[names], events
        )
        x = pd.concat([x, extras], axis=1)
        if np.isinf(x.to_numpy()).any():
            raise ValueError("Nonfinite feature")

        sigma = ret[names].std().clip(lower=1e-5)
        adv = (p[names] * vol[names]).tail(20).median()
        score = combine(history, x, i) if len(names) >= 10 else None
        qty = {}
        forecasts = {}
        state = diagnostic(ic)
        if score is not None:
            anchor = p[names].iloc[-1]
            forecasts = (score * sigma * np.sqrt(H)).to_dict()
            costs = []
            for sym in names:
                px = anchor[sym]
                q = max(1, int(100000 / px))
                costs.append(
                    sum(
                        expense(fees, side, q, px, day, sigma[sym], adv[sym])
                        for side in ("BUY", "SELL")
                    )
                    / (q * px)
                )
            weights = allocation(
                (score * sigma * np.sqrt(H)).to_numpy(),
                ret[names],
                np.asarray(costs),
                0.001 * adv / nav,
                1 - nav / peak,
            )
            if state["state"] == "PROBATION":
                weights *= 0.5
            for sym, w in zip(names, weights):
                q = int(nav * w / anchor[sym])
                if q * anchor[sym] >= 120000:
                    qty[sym] = q
        # From here onward the order sizes are frozen.
        first, last = dates[i + 1], dates[i + H]
        entry = op.loc[first, names]
        exit_px = price.loc[last, names]
        label = (
            exit_px / p[names].iloc[-1] - 1 - beta[names] * (m[last] / m[day] - 1)
        ) / (sigma * np.sqrt(H))
        ok = np.isfinite(label) & exit_px.gt(0)
        obs = None
        if ok.sum() >= 10:
            y = label[ok].to_numpy()
            history.append((i + H, x[ok].to_numpy(), y))
            if score is not None and score[ok].nunique() > 1 and np.std(y) > 0:
                obs = float(spearmanr(score[ok], y).statistic)
                ic.append(obs)
        cash = nav
        trades = []
        for sym, q in qty.items():
            a = entry[sym]
            if (
                not np.isfinite(a)
                or not 0 < a <= 1.01 * p[sym].iloc[-1]
                or not volume.loc[first, sym] >= q
            ):
                continue
            buy = expense(fees, "BUY", q, a, first, sigma[sym], adv[sym])
            if q * a + buy > cash:
                continue
            b = exit_px[sym]
            if (
                not ok[sym]
                or not volume.loc[last, sym] >= q
                or not (price.loc[first:last, sym] > 0).all()
            ):
                raise ValueError(f"Unresolved position {sym} {last}")
            sell = expense(fees, "SELL", q, b, last, sigma[sym], adv[sym])
            cash -= q * a + buy
            trades.append(
                {
                    "symbol": sym,
                    "qty": q,
                    "entry": a,
                    "exit": b,
                    "buy": buy,
                    "sell": sell,
                    "net": q * (b - a) - buy - sell,
                }
            )
        marks = []
        for d in dates[i + 1 : i + H + 1]:
            marked = cash + sum(
                t["qty"] * price.loc[d, t["symbol"]] - (t["sell"] if d == last else 0)
                for t in trades
            )
            daily.append(marked / nav - 1)
            nav = marked
            peak = max(peak, nav)
            marks.append([d, nav, float(m[d])])
        save(
            {
                "signal": day,
                "first": first,
                "last": last,
                "eligible": len(names),
                "missing_labels": int((~ok).sum()),
                "trades": trades,
                "daily": marks,
                "expected_residual": forecasts,
                "actual_residual": (label[ok] * sigma[ok] * np.sqrt(H)).to_dict(),
                "feature_counts": counts,
                "oos_ic": obs,
                "factor_ic": {
                    key: float(spearmanr(x.loc[ok, key], label[ok]).statistic)
                    for key in x
                    if ok.sum() >= 10
                    and x.loc[ok, key].nunique() > 1
                    and label[ok].nunique() > 1
                },
                "prior_monitor": state,
            }
        )
    return daily, diagnostic(ic)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", action="store_true")
    parser.add_argument("--trials", type=int, default=311)
    parser.add_argument("--import-releases", type=Path)
    args = parser.parse_args()
    root = Path(data.ROOT)
    if args.import_releases:
        if args.run:
            parser.error("Separate ingestion from execution")
        vintages.ingest(root, args.import_releases)
    from .data_layer.issuer_ledger import quarterly

    releases = quarterly(root, vintages.load(root))
    events = vintages.review_events(root)
    print("Dated release rows", len(releases), "review changes", len(events))

    print(
        "EXPLORATORY · assumed fees · adjusted closes · unverified roster · no live promotion"
    )
    with closing(duckdb.connect(str(root / "focus.duckdb"), read_only=True)) as db:
        print(START, END, "through development only", FAMILIES)
        if not args.run:
            print("Plan only. No training or replay.")
            return
        roster = db.execute(
            "select day,symbol from panel where day between ? and ?", [START, END]
        ).df()
        frame = db.execute(
            "select day,symbol,opening,closing,volume from stock where day between ? and ? and origin='Upstox adjusted'",
            [START, END],
        ).df()
    for obj in (roster, frame):
        obj["day"] = obj.day.dt.strftime("%Y-%m-%d")
    mask = roster.groupby("day").symbol.agg(set).to_dict()
    if not all(len(v) == 50 for v in mask.values()) or set(mask) != set(frame.day):
        raise ValueError("Incomplete calendar or roster")
    tri = pd.Series(dict(levels(root, "tri"))).loc[START:END]
    if set(tri.index) != set(mask):
        raise ValueError("Calendar disagreement")
    h = hashlib.sha256(Path(__file__).read_bytes())
    h.update(Path(vintages.__file__).read_bytes())
    h.update(Path(quarterly.__code__.co_filename).read_bytes())
    h.update(json.dumps(events).encode())
    for obj in (frame, roster, tri, releases):
        h.update(pd.util.hash_pandas_object(obj).values.tobytes())
    rid = uuid.uuid4().hex
    with closing(sqlite3.connect(root / "v2.sqlite")) as log:
        log.executescript(
            "create table if not exists trials(id primary key,revision,state,summary);create table if not exists cohorts(id,day,payload,primary key(id,day));"
        )
        log.execute(
            "insert into trials values(?,?,'running',null)", (rid, h.hexdigest())
        )
        log.commit()
        print(rid, flush=True)

        counts = {}
        signal_ic = {}

        def save(row):
            for key, n in row["feature_counts"].items():
                counts[key] = counts.get(key, 0) + n
            for key, ic in row["factor_ic"].items():
                signal_ic.setdefault(key, []).append(ic)

            log.execute(
                "insert into cohorts values(?,?,?)",
                (rid, row["signal"], json.dumps(row, allow_nan=False)),
            )
            log.commit()
            print(row["last"], flush=True)

        try:
            returns, report = replay(
                frame, mask, tri, save, releases=releases, events=events
            )
            report["release_coverage"] = counts
            report["factor_diagnostics"] = {
                key: diagnostic(values) for key, values in signal_ic.items()
            }
            trials = (
                max(311, args.trials)
                + log.execute("select count(*) from trials").fetchone()[0]
            )
            benchmark = (
                tri.pct_change(fill_method=None).iloc[61 : 61 + len(returns)].to_numpy()
            )
            portfolio = np.array(returns)
            beta = float(np.cov(portfolio, benchmark)[0, 1] / np.var(benchmark, ddof=1))
            residual = portfolio - beta * benchmark
            curve = np.cumprod(np.r_[1.0, 1 + portfolio])
            report.update(
                total_return_pct=100 * (curve[-1] - 1),
                tri_return_pct=100 * (np.prod(1 + benchmark) - 1),
                max_drawdown_pct=100
                * float((curve / np.maximum.accumulate(curve) - 1).min()),
                beta=beta,
                residual_sharpe=float(residual.mean() / residual.std() * np.sqrt(252))
                if residual.std() > 0
                else None,
            )
            report.update(
                dsr=deflated_sharpe_ratio(returns, n_trials=trials),
                g0="BLOCKED: PIT and corporate actions incomplete",
            )
            log.execute(
                "update trials set state='complete',summary=? where id=?",
                (json.dumps(report, allow_nan=False), rid),
            )
            print(report)
        except (Exception, KeyboardInterrupt):
            log.execute("update trials set state='interrupted' where id=?", (rid,))
            raise
        finally:
            log.commit()


if __name__ == "__main__":
    main()
