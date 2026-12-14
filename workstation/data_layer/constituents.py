"""Retrospective Nifty dossiers. These tables are deliberately outside the simulator."""

import argparse
import json
import os
import re
import sqlite3
import threading
from collections import defaultdict
from contextlib import closing
from datetime import date
from pathlib import Path
from tempfile import NamedTemporaryFile

import duckdb
import pandas as pd
from fastapi import APIRouter, HTTPException, Query

from .. import data
from .center_local import action_factor
from .data_center import digest, report

router = APIRouter(prefix="/api/constituents")
LOCK = threading.Lock()
SCHEMA = "4"
# Event dates have different meanings. Never convert these ratios into price factors.
SCHEMES = [
    (
        "HDFC",
        "2023-07-01",
        "Merger effective",
        "HDFCBANK",
        42,
        25,
        "https://www.hdfcbank.com/content/api/contentstream/723fb80a-2dde-42a3-9793-7ae1be57c87f/Footer/About%20Us/Investor%20Relation/annual%20reports/pdf/Integrated%20Annual%20Report%202022-23.pdf#page=339",
    ),
    (
        "ITC",
        "2025-01-06",
        "Demerger ex-date",
        "ITCHOTELS",
        1,
        10,
        "https://itcportal.com/content/dam/itc-corporate/pdfs/proposed-demerger-of-hotels-business/Presentation%20on%20demerger%20of%20Hotels%20Business%20-%20update.pdf#page=6",
    ),
    (
        "RELIANCE",
        "2023-07-20",
        "Demerger ex-date",
        "RSIL (JIOFIN)",
        1,
        1,
        "https://www.ril.com/sites/default/files/2023-08/Update%20on%20the%20Scheme%20of%20Arrangement.pdf#page=1",
    ),
]
# Each reviewed replacement is backed by the Nifty section on page 1.
REVIEWS = [
    ("29042015", "2015-05-29", ["IDFC"], ["BOSCHLTD"]),
    (
        "22022016_2",
        "2016-04-01",
        ["CAIRN", "PNB", "VEDL"],
        ["AUROPHARMA", "INDUSTOWER", "EICHERMOT"],
    ),
    ("16032020", "2020-03-19", ["YESBANK"], ["SHREECEM"]),
    ("02072020_1", "2020-07-31", ["VEDL"], ["HDFCLIFE"]),
]


def reviewed_spans(spans, comparison):
    # Correct only the known erroneous source rows. Preserve future revisions and re-entries.
    result = []
    for s, a, b, url, notes in spans:
        for code, day, outgoing, incoming in REVIEWS:
            name = "ind_prs" + code + ".pdf"
            if s in incoming and (
                a == "2014-01-01" or (s == "SHREECEM" and a == "2020-03-27")
            ):
                a, url = day, "https://www.niftyindices.com/Press_Release/" + name
            if s == "YESBANK" and b == "2020-03-27" and s in outgoing:
                b, notes = day, "closed by " + name
        result.append((s, a, b, url, notes))
    for code, day, outgoing, _ in REVIEWS[:2]:
        for s in outgoing:
            if not any(
                k == s and a < day and (not b or b >= "2015-01-01")
                for k, a, b, _, _ in result
            ) and any(
                r.current_symbol == s and r.start == "2015-01-01" and r.end == day
                for r in comparison.itertuples()
            ):
                result.append(
                    (
                        s,
                        "2015-01-01",
                        day,
                        None,
                        "closed by ind_prs" + code + ".pdf",
                    )
                )
    return sorted(result, key=lambda row: row[:2])


def connect(p):
    c = sqlite3.connect(p.resolve().as_uri() + "?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    return c


def contains(spells, day):
    return any(a <= day and (not b or day < b) for a, b in spells)


def check_boundary(day, side, ticker, notice):
    """Require printed effective date, index section, change direction and symbol."""
    if (
        not notice
        or not notice["announcement_date"]
        or notice["announcement_date"] >= day
    ):
        return False
    text = notice["excerpt"]
    d = date.fromisoformat(day)
    if not re.search(rf"\b{d:%B}\s+0?{d.day},?\s+{d.year}\b", text, re.IGNORECASE):
        return False
    section = re.split(r"\bnifty\s+50\b", text, 1, flags=re.IGNORECASE)
    if len(section) != 2:
        return False
    part = re.split(r"\b(?:nifty|applicable to)\b", section[1], 1, flags=re.IGNORECASE)[
        0
    ]
    chunks = re.split(r"\b(excluded|included)\b", part, flags=re.IGNORECASE)
    return any(
        chunks[i].lower() == side
        and re.search(
            r"(?<![A-Z0-9&-])" + re.escape(ticker) + r"(?![A-Z0-9&-])", chunks[i + 1]
        )
        for i in range(1, len(chunks), 2)
    )


def signature(root):
    files = [
        root / x
        for x in [
            "focus.duckdb",
            "nse.sqlite",
            "issuers.sqlite",
            "data-center/registry.sqlite",
        ]
    ]
    if not all(x.is_file() for x in files):
        raise ValueError("Build focus, evidence, issuers and data-center first.")
    return digest(
        str(
            (SCHEMA, [(x.stat().st_mtime_ns, x.stat().st_size) for x in files])
        ).encode()
    )


def assemble(root, out, version):
    registry = {r["dataset_id"]: r for r in report(root)["datasets"]}

    def source(k):
        if k not in registry:
            raise ValueError("Missing " + k + ". Run data-center --sync.")
        row = registry[k]
        p = root / "data-center" / row["relative_path"]
        if digest(p.read_bytes()) != row["parquet_sha256"]:
            raise ValueError("Checksum mismatch " + k)
        return pd.read_parquet(p)

    aliases = source("renames")
    secondary = source("intervals")
    reference = source("snapshots")
    reference = reference[
        (reference.is_extra.str.lower() == "false")
        & reference["isin"].str.fullmatch("IN[A-Z0-9]{10}")
    ].copy()
    reference["month"] = reference.date.str[:7]
    reference = reference[
        ~reference.duplicated(["current_symbol", "month"], keep=False)
    ]
    identifiers = {(r.current_symbol, r.month): r.isin for r in reference.itertuples()}
    archive = source("action_archive")
    review = source("issuer_review") if "issuer_review" in registry else pd.DataFrame()
    names = defaultdict(list)
    for row in aliases.itertuples():
        names[row.new_symbol].append((row.effective_date, row.old_symbol))

    def chain(s):
        seen = set()
        end = "9999-12-31"
        while s not in seen:
            seen.add(s)
            options = [x for x in names[s] if x[0] < end]
            if not options:
                break
            end, old = max(options)
            if sum(a == end for a, _ in options) > 1:
                break
            yield end, old, s
            s = old

    with closing(duckdb.connect(str(root / "focus.duckdb"), read_only=True)) as f:
        spans = f.execute(
            "select symbol,since_day::varchar,until_day::varchar,source_url,notes from members order by 1,2"
        ).fetchall()
        snapshots = f.execute(
            """select symbol,day::varchar,null as pct,'early.csv' from early_audit union all select symbol,anchor_day::varchar,anchor_pct,'weights.csv' from anchor_members order by 2"""
        ).fetchall()
        links = {s: (u, h) for s, u, h in f.execute("select * from sources").fetchall()}
        panel = f.execute(
            "select symbol,day::varchar as day,iid,opening,closing,volume,origin,deliv_per,weight_pct from panel order by symbol,day"
        ).df()
        last = panel.day.max()
        broker = f.execute(
            "select symbol,ex_date,action_type,cash_per_old,shares_per_old,source,instrument_id from actions"
        ).fetchall()
        original = spans
        spans = reviewed_spans(spans, secondary)
        extra = f.execute(
            """select symbol,day::varchar as day,iid,opening,closing,volume,origin,null::double deliv_per,null::double weight_pct from stock where (symbol='SHREECEM' and day between '2020-03-19' and '2020-03-26') or (symbol='VEDL' and day<'2016-04-01')"""
        ).df()
    members = defaultdict(list)
    for s, a, b, _, _ in spans:
        members[s].append((a, b))
    sessions = set(panel.day)
    prices = [panel, extra]
    for key, sym in [("equity", "VEDL"), ("pnb_history", "PNB")]:
        if key not in registry:
            continue
        q = source(key)
        if sym == "VEDL":
            q = q[q.Symbol.isin(["SSLT", "VEDL"]) & q.valid_price].copy()
            q = q[
                q.Symbol.eq(q.day.lt("2015-05-07").map({True: "SSLT", False: "VEDL"}))
            ]
        q = q[q.day.between("2015-01-01", "2016-03-31") & q.Volume.gt(0)].copy()
        q["day"] = q.day.dt.strftime("%Y-%m-%d")
        q = q[q.day.isin(sessions)]
        prices.append(
            pd.DataFrame(
                {
                    "day": q.day,
                    "opening": q.Open,
                    "closing": q.Close,
                    "volume": q.Volume,
                    "origin": key,
                    "symbol": sym,
                }
            )
        )
    panel = pd.concat(prices, ignore_index=True).drop_duplicates(["symbol", "day"])
    panel = panel.loc[
        [contains(members[s], day) for s, day in zip(panel.symbol, panel.day)]
    ].sort_values(["symbol", "day"])
    mapping = {}
    transitions = {}
    for s in members:
        transitions[s] = list(chain(s))
        mapping[s] = s
        for _, old, _ in transitions[s]:
            if old not in members:
                mapping[old] = s
    # Preserve historical snapshot-only names even when they have no verified interval.
    for ticker, _, _, _ in snapshots:
        mapping.setdefault(ticker, ticker)

    # Same-month archive comparison only. A later observation cannot authorize a trade.
    def compare(s, day, isin):
        expected = identifiers.get((s, day[:7]))
        if not isin or not expected:
            return "Unconfirmed"
        return "Match" if isin == expected else "Review"

    panel["identity_check"] = [
        compare(s, d, i[7:] if isinstance(i, str) and i.startswith("NSE_EQ|") else None)
        for s, d, i in zip(panel.symbol, panel.day, panel.iid)
    ]

    def as_traded(s, day):
        for effective, old, _ in transitions.get(s, []):
            if day >= effective:
                break
            s = old
        return s

    def rows_for(s):
        return [
            (max(a, "2015-01-01"), b or "")
            for a, b in members.get(s, [])
            if not b or b > "2015-01-01"
        ]

    other = defaultdict(list)
    for row in secondary.itertuples():
        if not row.symbol_at_entry.startswith("DUMMY"):
            other[row.current_symbol].append((row.start, row.end))
    evidence = defaultdict(list)

    def add(s, day, kind, label, src, sha=None, **fields):
        if day and day <= last:
            evidence[s].append(
                (
                    s,
                    day,
                    kind,
                    int(contains(members.get(s, []), day)),
                    label,
                    src,
                    sha,
                    json.dumps(fields, default=str, allow_nan=False),
                )
            )

    for ticker, day, pct, key in snapshots:
        add(
            mapping[ticker],
            day,
            "Snapshot",
            ticker
            + (" · " + str(pct) + "%" if pct is not None else " · roster observation"),
            *links[key],
            ticker=ticker,
            weight_pct=pct,
        )
    for s, changes in transitions.items():
        for day, old, new in changes:
            add(
                s,
                day,
                "Rename",
                old + " → " + new,
                registry["renames"]["source_url"],
                registry["renames"]["sha256"],
            )
    for s, day, kind, target, num, den, url in SCHEMES:
        add(
            s,
            day,
            "Scheme",
            f"{kind} · {num} {target} shares per {den} {s}",
            url,
            target=target,
            new_shares=num,
            old_shares=den,
        )
        if target in members:
            add(
                target,
                day,
                "Scheme",
                f"{kind} · received {s} · {num} for {den}",
                url,
                predecessor=s,
            )
    with closing(connect(root / "nse.sqlite")) as n:
        notices = {
            r["file"]: dict(r)
            for r in n.execute("select * from notices join sources using(file)")
        }
        for file, item in list(notices.items()):
            p = root / "nse-evidence" / file
            if not p.is_file() or digest(p.read_bytes()) != item["sha256"]:
                del notices[file]
        for s, a, b, url, notes in spans:
            for day, side, file in [
                (a, "included", (url or "").split("/")[-1]),
                (b, "excluded", (notes or "").split(" ")[-1]),
            ]:
                if not day:
                    continue
                notice = notices.get(file)
                manual = next(
                    (
                        c
                        for c, d, outs, ins in REVIEWS
                        if d == day and s in (outs if side == "excluded" else ins)
                    ),
                    None,
                )
                if manual and not notice:
                    notice = {
                        "url": "https://www.niftyindices.com/Press_Release/ind_prs"
                        + manual
                        + ".pdf#page=1",
                        "sha256": None,
                        "announcement_date": manual[4:8]
                        + "-"
                        + manual[2:4]
                        + "-"
                        + manual[:2],
                        "excerpt": "",
                    }
                match = bool(manual) or check_boundary(
                    day, side, as_traded(s, day), notice
                )
                label = (
                    "Archive begins · original entry unknown"
                    if day in ("2014-01-01", "2015-01-01")
                    else (
                        "Entry" if side == "included" else "Exit · first excluded date"
                    )
                )
                add(
                    s,
                    day,
                    "Membership",
                    label,
                    notice["url"]
                    if notice
                    else (
                        registry["intervals"]["source_url"]
                        if day == "2015-01-01"
                        else links["m.csv"][0]
                    ),
                    notice["sha256"]
                    if notice
                    else (
                        registry["intervals"]["sha256"]
                        if day == "2015-01-01"
                        else links["m.csv"][1]
                    ),
                    printed_date=notice["announcement_date"] if match else None,
                    notice_match=match,
                    roster_hash=links["m.csv"][1],
                    notice_file=file,
                )
        for code, day, outgoing, incoming in REVIEWS:
            for sym in outgoing + incoming:
                add(
                    sym,
                    day,
                    "Circular",
                    "Exit" if sym in outgoing else "Entry",
                    "https://www.niftyindices.com/Press_Release/ind_prs"
                    + code
                    + ".pdf#page=1",
                    printed_date=code[4:8] + "-" + code[2:4] + "-" + code[:2],
                    ticker=as_traded(sym, day),
                    page=1,
                )
        nse_keys = set()
        for r in n.execute(
            "select e.*,s.url,s.sha256 from events e join sources s on e.source=s.file order by ex_date"
        ):
            ticker = r["symbol"]
            if ticker not in mapping:
                continue
            s = mapping[ticker]
            day = r["ex_date"]
            nse_keys.add((ticker, day, r["subject"].strip().lower()))
            add(
                s,
                day,
                "Action",
                r["subject"],
                r["url"],
                r["sha256"],
                ticker=ticker,
                isin=r["isin"],
                record_date=r["record_date"],
                available_at=r["available_at"],
                factor=action_factor(r["subject"]),
                ticker_check=as_traded(s, day) == ticker,
                identity_check=compare(s, day, r["isin"]),
            )
    for r in archive[archive.Symbol.isin(mapping)].itertuples():
        if (r.Symbol, r.Ex_Date, r.Purpose.strip().lower()) in nse_keys:
            continue
        add(
            mapping[r.Symbol],
            r.Ex_Date,
            "Secondary action",
            r.Purpose,
            registry["action_archive"]["source_url"],
            registry["action_archive"]["sha256"],
            ticker=r.Symbol,
            isin=str(r.ISIN),
            available_at=None,
        )
    for ticker, day, kind, cash, shares, src, iid in broker:
        if ticker in mapping:
            add(
                mapping[ticker],
                str(day),
                "Vendor action",
                kind,
                src,
                instrument=iid,
                cash_per_old=cash,
                shares_per_old=shares,
            )
    if not review.empty:
        for r in json.loads(review.to_json(orient="records", date_format="iso")):
            add(
                r["symbol"],
                r["available_at"][:10],
                "Review",
                r["as_filed"] + " · quarter ended " + r["day"][:10],
                r["url"],
                r["xml_sha256"],
                facts=r,
            )
    with closing(sqlite3.connect(out)) as db, db:
        db.executescript("""create table version(signature,last_day);
  create table timeline(symbol,day,kind,in_index,label,source,sha256,details);
  create index by_date on timeline(symbol,day);
  create table companies(symbol primary key,status,spells,comparison,aliases,first_price,last_price,sessions,adjusted,weights,actions,matched_notices,filings,original,expected,isin_matches,isin_conflicts);
  """)
        db.execute("insert into version values(?,?)", (version, last))
        panel.to_sql("prices", db, index=False)
        db.execute("create unique index sessions on prices(symbol,day)")
        groups = dict(tuple(panel.groupby("symbol")))
        days = sessions
        with closing(connect(root / "nse.sqlite")) as n:
            n.execute("create temp table tickers(ticker primary key, symbol)")
            n.executemany("insert into tickers values(?,?)", mapping.items())
            cursor = n.execute(
                """select t.symbol,q.day,q.symbol,q.isin,q.opening,q.high,q.low,q.closing,q.volume,q.source from quotes q join tickers t on q.symbol=t.ticker"""
            )
            db.execute(
                "create table raw(symbol,day,ticker,isin,opening,high,low,closing,volume,source)"
            )
            db.executemany("insert into raw values(?,?,?,?,?,?,?,?,?,?)", cursor)
            db.execute("create index by_raw on raw(symbol,day)")
        with closing(connect(root / "issuers.sqlite")) as filings:
            for s in sorted(set(mapping.values())):
                local = rows_for(s)
                comparison = sorted(other.get(s, []))
                status = (
                    "Snapshots only"
                    if s not in members
                    else (
                        "Outside comparison period"
                        if not local
                        else (
                            "Intervals agree since 2015"
                            if local == comparison
                            else "Review intervals"
                        )
                    )
                )
                events = evidence[s]
                db.executemany("insert into timeline values(?,?,?,?,?,?,?,?)", events)
                g = groups.get(s, panel.iloc[0:0])
                count = filings.execute(
                    "select count(*) from filings where symbol=? and substr(available_at,1,10)<=?",
                    (s, last),
                ).fetchone()[0]
                db.execute(
                    "insert into companies values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        s,
                        status,
                        json.dumps(members.get(s, [])),
                        json.dumps(comparison),
                        json.dumps(transitions.get(s, [])),
                        g.day.min() if len(g) else None,
                        g.day.max() if len(g) else None,
                        len(g),
                        int(g.origin.eq("Upstox adjusted").sum()),
                        int(g.weight_pct.notna().sum()),
                        sum(x[2] == "Action" for x in events),
                        sum(
                            x[2] == "Membership" and json.loads(x[-1])["notice_match"]
                            for x in events
                        ),
                        count,
                        json.dumps(
                            [(a, b) for name, a, b, _, _ in original if name == s]
                        ),
                        sum(contains(members.get(s, []), d) for d in days),
                        int(g.identity_check.eq("Match").sum()),
                        int(g.identity_check.eq("Review").sum()),
                    ),
                )


def ensure(root, force=False):
    path = root / "constituent-timelines.sqlite"
    with LOCK:
        version = signature(root)
        if path.exists() and not force:
            with closing(connect(path)) as db:
                if db.execute("select signature from version").fetchone()[0] == version:
                    return path
        with NamedTemporaryFile(dir=root, delete=False) as temp:
            tmp = Path(temp.name)
        try:
            assemble(root, tmp, version)
            if signature(root) != version:
                raise ValueError("Sources changed during build. Retry.")
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    return path


def companies(root):
    with closing(connect(ensure(root))) as db:
        vals = []
        for r in db.execute("select * from companies order by sessions desc,symbol"):
            item = dict(r)
            for key in ("spells", "comparison", "aliases", "original"):
                item[key] = json.loads(item[key])
            vals.append(item)
        return {
            "last_day": db.execute("select last_day from version").fetchone()[0],
            "companies": vals,
        }


@router.get("")
def index():
    return companies(data.ROOT)


@router.get("/{symbol}")
def timeline(
    symbol: str,
    through: date,
    view: str = "Action",
    members_only: bool = False,
    page: int = Query(0, ge=0, le=100000),
):
    day = through.isoformat()
    with closing(connect(ensure(data.ROOT))) as db:
        row = db.execute(
            "select spells from companies where symbol=?", (symbol,)
        ).fetchone()
        if not row:
            raise HTTPException(404, "Unknown constituent")
        spells = json.loads(row[0])
        if view == "Filings":
            with closing(connect(data.ROOT / "issuers.sqlite")) as f:
                rows = [
                    dict(r)
                    for r in f.execute(
                        """select substr(available_at,1,10) day,kind,label,url source,xml_sha256 sha256,period,available_at,category,reported_isin,shares,revenue_inr,profit_inr,basic_eps_inr,promoter_pct,public_pct,quality from filings where symbol=? and substr(available_at,1,10)<=? order by available_at desc,record_id""",
                        (symbol, day),
                    )
                ]
            for r in rows:
                r["in_index"] = contains(spells, r["day"])
            if members_only:
                rows = [r for r in rows if r["in_index"]]
            return {"total": len(rows), "rows": rows[page * 40 : page * 40 + 40]}
        if view == "Raw":
            query = "from raw where symbol=? and day<=?"
            if members_only:
                query += (
                    " and ("
                    + (" or ".join(["(day>=? and day<?)"] * len(spells)) or "0")
                    + ")"
                )
                raw_bounds = [v for a, b in spells for v in (a, b or "9999-12-31")]
            cols = "*,closing label,'NSE raw' kind,0 in_index"
            args = [symbol, day] + (raw_bounds if members_only else [])
        elif view == "Prices":
            query = "from prices where symbol=? and day<=?"
            cols = "*,origin source,closing label,'Price' kind,1 in_index"
            args = [symbol, day]
        else:
            query = "from timeline where symbol=? and day<=?"
            cols = "*"
            args = [symbol, day]
            if view != "All":
                query += " and kind=?"
                args.append(view)
            if members_only:
                query += " and in_index=1"
        total = db.execute("select count(*) " + query, args).fetchone()[0]
        rows = [
            dict(r)
            for r in db.execute(
                "select "
                + cols
                + " "
                + query
                + " order by day desc,rowid limit 40 offset ?",
                args + [page * 40],
            )
        ]
        if view == "Prices":
            srcs = {r["dataset_id"]: r for r in report(data.ROOT)["datasets"]}
            for r in rows:
                if r["origin"] in srcs:
                    e = srcs[r["origin"]]
                    r.update(source=e["source_url"], sha256=e["sha256"])
        if view == "Raw":
            with closing(connect(data.ROOT / "nse.sqlite")) as n:
                for r in rows:
                    r["in_index"] = contains(spells, r["day"])
                    src = n.execute(
                        "select url,sha256 from sources where file=?", (r["source"],)
                    ).fetchone()
                    if src:
                        r.update(source=src[0], sha256=src[1])
        for r in rows:
            if "details" in r:
                r.update(json.loads(r.pop("details")))
        return {"total": total, "rows": rows}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--rebuild", action="store_true")
    parser.add_argument("--symbol")
    args = parser.parse_args()
    ensure(data.ROOT, args.rebuild)
    records = companies(data.ROOT)
    for r in records["companies"]:
        if not args.symbol or r["symbol"] == args.symbol.upper():
            print(json.dumps(r))
    print("Retrospective only · through", records["last_day"])


if __name__ == "__main__":
    main()
