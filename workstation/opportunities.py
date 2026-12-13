"""Strategy specifications and prequential diagnostics. No provider connections."""

from itertools import combinations, permutations


def variants(engines, mode):
    for name in engines:
        yield name, (name,), (1,)
    if mode == "single":
        return
    for size in range(2, len(engines) + 1):
        for names in combinations(sorted(engines), size):
            yield " + ".join(names), names, (1,) * size
    if mode == "weighted":
        for first, second in permutations(sorted(engines), 2):
            yield f"2×{first} + {second}", (first, second), (2, 1)


def blended(scores, engines, mode):
    if mode == "single":
        return scores
    ranks = {k: v.rank(pct=True) for k, v in scores.items() if k in engines}
    result = {}
    for key, names, weights in variants(engines, mode):
        if not set(names) <= ranks.keys():
            continue
        if len(names) == 1:
            result[key] = scores[key]
        else:
            result[key] = sum(ranks[n] * w for n, w in zip(names, weights)) / sum(
                weights
            )
    return result


def diagnostics(db, rid):
    # Outcomes are joined only for retrospective validation. They never enter live ranks.
    summary = [
        dict(r)
        for r in db.execute(
            """
        SELECT engine,count(*) forecasts,avg(probability) mean_probability,avg(actual>0) hit_rate,
        avg((probability-(actual>0))*(probability-(actual>0))) brier,
        avg(abs(error)) mae_pp,avg(actual) net_pct
        FROM signals s JOIN outcomes o ON s.id=o.signal
        WHERE run=? AND probability IS NOT NULL GROUP BY engine ORDER BY brier,engine""",
            [rid],
        )
    ]
    bins = [
        dict(r)
        for r in db.execute(
            """
        SELECT engine,min(9,cast(probability*10 as integer)) bucket,count(*) n,
          avg(probability) probability,avg(actual>0) hit_rate
        FROM signals s JOIN outcomes o ON s.id=o.signal
        WHERE run=? AND probability IS NOT NULL GROUP BY 1,2 ORDER BY 1,2""",
            [rid],
        )
    ]
    sectors = [
        dict(r)
        for r in db.execute(
            """
        SELECT sector,regime,engine,count(*) n,avg(actual) net_pct,avg(actual>0) hit_rate
        FROM signals s JOIN outcomes o ON s.id=o.signal
        WHERE run=? AND sector IS NOT NULL GROUP BY 1,2,3 ORDER BY net_pct DESC LIMIT 100""",
            [rid],
        )
    ]
    return {"calibration": summary, "bins": bins, "sectors": sectors}


def ranked(rows):
    # Deduplicate overlapping strategy picks without averaging dependent forecasts.
    choices = {}
    for row in rows:
        k = row["symbol"]
        if k not in choices:
            choices[k] = []
        choices[k].append(row)

    def key(r):
        p = r["probability"]
        return (
            p is None,
            -p if p is not None else 0,
            -(r["expected"] or 0),
            r["rank"],
            r["engine"],
        )

    out = []
    for recs in choices.values():
        best = min(recs, key=key)
        out.append({**best, "votes": len(recs)})
    return sorted(out, key=key)


def ticket_totals(row, qty):
    if row["entry"] is None:
        return {"state": "awaiting entry"}
    spent = qty * row["entry"] + row["buy_cost"]
    if row["exit"] is None:
        return {"state": "open", "invested": round(spent, 2)}
    recovered = qty * row["exit"] - row["sell_cost"]
    return {
        "state": "closed",
        "invested": round(spent, 2),
        "pnl_inr": round(recovered - spent, 2),
        "cost_inr": round(row["buy_cost"] + row["sell_cost"], 2),
    }
