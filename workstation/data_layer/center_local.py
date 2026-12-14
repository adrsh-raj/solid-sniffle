"""Reconcile local evidence without changing prices or identity in the strategy catalog."""

import gzip
import re
import sqlite3
from contextlib import closing
from xml.etree import ElementTree as ET

import duckdb
import pandas as pd

from .data_center import digest, fail, now, publish
from .issuer_ledger import numeric


def action_factor(subject):
    # Only plain equity actions. Exclude preference shares, combinations and mergers.
    m = re.fullmatch(r"Bonus[ -]*(\d+)\s*:\s*(\d+)", subject.strip(), re.IGNORECASE)
    if m:
        a, b = map(int, m.groups())
        if a and b:
            return b / (a + b)
    m = re.fullmatch(
        r"Face Value Split(?: \(Sub-Division\))?[ -]*(?:From )?R[se]\.? *(\d+)(?:/-)?(?: Per Share)? To R[se]\.? *(\d+)(?:/-)?(?: Per Share)?",
        subject.strip(),
        re.IGNORECASE,
    )
    if m:
        a, b = map(int, m.groups())
        if a > b > 0:
            return b / a
    return None


def adjust(prices, events):
    """Retrospective split/bonus-only candidates through the last raw quote per symbol."""
    f = prices.loc[
        prices.valid_price, ["day", "Symbol", "Close", "source_sha256"]
    ].copy()
    f["factor"] = 1.0
    for symbol, g in f.groupby("Symbol"):
        e = events[
            (events.symbol == symbol) & events.day.between(g.day.min(), g.day.max())
        ].drop_duplicates(["day", "subject"])
        e = e[~e.duplicated("day", keep=False)]
        for r in e.dropna(subset=["factor"]).itertuples():
            f.loc[g.index[g.day < r.day], "factor"] *= r.factor
    f["partial_close"] = f.Close * f.factor
    return f


def extract(raw, symbol, period, aliases):
    if len(raw) > 5000000 or b"<!DOCTYPE" in raw.upper():
        raise ValueError("unsafe XML")
    t = ET.fromstring(raw)

    def fact(tag, unit=None):
        vals = {
            e.text
            for e in t.findall("{*}" + tag)
            if e.get("contextRef") == "OneD"
            and (unit is None or e.get("unitRef", "").lower() == unit)
        }
        if len(vals) != 1:
            return None
        value = vals.pop()
        return numeric(value) if unit else value

    name = fact("Symbol")
    if not name or (
        name != symbol
        and not any(
            old == name and new == symbol and period < effective
            for old, new, effective in aliases
        )
    ):
        return
    if fact("DateOfEndOfReportingPeriod") != period or fact(
        "NatureOfReportStandaloneConsolidated"
    ) not in (None, "Consolidated"):
        return
    end = pd.Timestamp(period)
    start = (end - pd.offsets.QuarterBegin(startingMonth=1)).date().isoformat()
    if not end.is_quarter_end:
        return
    for c in t.findall("{*}context"):
        if c.get("id") == "OneD" and (
            c.find(".//{*}segment") is not None
            or c.find("{*}scenario") is not None
            or c.findtext("{*}period/{*}endDate") != period
            or c.findtext("{*}period/{*}startDate") != start
        ):
            return
    bank = fact("InterestEarned", "inr") is not None
    if bank:
        if (
            fact("ReportingQuarter")
            != {
                3: "Fourth quarter",
                6: "First quarter",
                9: "Second quarter",
                12: "Third quarter",
            }[end.month]
        ):
            return
    elif fact("DateOfStartOfReportingPeriod") != start:
        return
    eps = fact(
        "BasicEarningsPerShareAfterExtraordinaryItems"
        if bank
        else "BasicEarningsLossPerShareFromContinuingAndDiscontinuedOperations",
        "inrpershare",
    )
    if eps is None:
        return
    return {
        "as_filed": name,
        "xml_isin": fact("ISIN"),
        "interest_inr": fact("InterestEarned", "inr"),
        "sales_inr": fact("RevenueFromOperations", "inr"),
        "period_profit_inr": fact(
            "ProfitLossForThePeriod" if bank else "ProfitLossForPeriod", "inr"
        ),
        "basic_eps_inr": eps,
    }


def filings(root, renames):
    aliases = set(zip(renames.old_symbol, renames.new_symbol, renames.effective_date))
    with closing(
        sqlite3.connect(
            (root / "issuers.sqlite").resolve().as_uri() + "?mode=ro", uri=True
        )
    ) as db:
        for s, isin, period, at, url, sha in db.execute(
            """select symbol,reported_isin,period,available_at,url,xml_sha256 from filings where kind='res' and quality!='parsed' and xml_sha256 is not null and label='Consolidated'"""
        ):
            with gzip.open(
                root / "issuer-source" / (digest(url.encode()) + ".xml.gz")
            ) as fp:
                raw = fp.read(5000001)
            if digest(raw) != sha:
                raise ValueError("XML checksum mismatch")
            try:
                fields = extract(raw, s, period, aliases)
            except ET.ParseError:
                continue
            if fields:
                yield dict(
                    day=period,
                    symbol=s,
                    metadata_isin=isin,
                    available_at=at,
                    url=url,
                    xml_sha256=sha,
                    **fields,
                )


def build_local(root, base, db):
    def read(k):
        r = db.execute(
            "select relative_path,parquet_sha256 from dataset_registry where dataset_id=?",
            (k,),
        ).fetchone()
        if not r or digest((base / r[0]).read_bytes()) != r[1]:
            raise ValueError("missing or damaged " + k)
        return pd.read_parquet(base / r[0])

    def save(k, cat, title, f, inputs, policy, expected=None):
        hashes = sorted({h for h in f.get("source_sha256", []) if isinstance(h, str)})
        frame = f.rename(
            columns={
                "source_sha256": "parent_sha256",
                "ingested_at": "parent_ingested_at",
            }
        )
        sha = digest(frame.to_csv(index=False).encode())
        prior = db.execute(
            "select last_updated from dataset_registry where dataset_id=? and sha256=?",
            (k, sha),
        ).fetchone()
        publish(
            base,
            db,
            k,
            cat,
            title,
            "Local research only",
            frame,
            expected,
            inputs,
            sha,
            prior[0] if prior else now(),
            policy + " Hash covers derived CSV. " + ", ".join(hashes),
        )

    try:
        docs = pd.DataFrame(filings(root, read("renames")))
        save(
            "issuer_review",
            "P1",
            "NSE · additional quarterly facts",
            docs,
            "issuers.sqlite + renames",
            "As filed. Check ISIN and demerger continuity before using.",
        )
    except (ValueError, OSError, sqlite3.Error, duckdb.Error, KeyError, TypeError) as e:
        fail(db, "issuer_review", e)
    try:
        yields = pd.concat(
            [
                read(r[0])
                for r in db.execute(
                    "select dataset_id from dataset_registry where dataset_id glob 'real[0-9]*' order by dataset_id"
                )
            ]
        )
        fx = pd.concat([read(i) for i in ["fed89", "fed99", "fed"]])
        for k, cat, title, f, inputs in [
            (
                "us_real_curve",
                "P2",
                "US Treasury · real yields (%)",
                yields,
                "realYYYY",
            ),
            (
                "usdinr",
                "P1",
                "Federal Reserve H.10 · INR per USD",
                fx,
                "fed89 + fed99 + fed",
            ),
        ]:
            if f.day.duplicated().any():
                raise ValueError("duplicate macro dates")
            save(k, cat, title, f, inputs, "Observation dates only.")
    except (ValueError, OSError, sqlite3.Error, duckdb.Error, KeyError, TypeError) as e:
        fail(db, "macro_join", e)
    try:
        with closing(
            sqlite3.connect(
                (root / "nse.sqlite").resolve().as_uri() + "?mode=ro", uri=True
            )
        ) as nse:
            cal = pd.read_sql(
                "select day from benchmark where series='pr'", nse, parse_dates=["day"]
            ).day
            events = pd.read_sql(
                "select ex_date day,symbol,isin,subject,source,available_at from events",
                nse,
                parse_dates=["day"],
            )
        flows = read("flows")
        flows["session"] = flows.day.isin(cal)
        ok = flows.consistent & flows.session
        save(
            "cash_checked",
            "P1",
            "FII/DII · NSE session and arithmetic checks",
            flows[ok],
            "flows + nse.sqlite",
            "Mixed dates corrected. Check publication times and units.",
            int(cal.between(flows.day.min(), flows.day.max()).sum()),
        )
        if (~ok).any():
            save(
                "cash_review",
                "P1",
                "Cash rows requiring review",
                flows[~ok],
                "flows + nse.sqlite",
                "Calendar or net mismatch. Excluded.",
            )
        events["factor"] = events.subject.fillna("").map(action_factor)
        raw = read("equity")
        save(
            "action_candidates",
            "P0",
            "NSE · plain splits and bonuses",
            events.dropna(subset=["factor"]),
            "nse.sqlite events",
            "Ex dates only. No announcement proof.",
        )
        prices = adjust(raw, events)
        save(
            "partial_adjustment",
            "P0",
            "Split and bonus candidates",
            prices,
            "equity + nse.sqlite events",
            "Retrospective only. Actions before 2004, dividends, mergers and complex events not covered.",
        )
    except (ValueError, OSError, sqlite3.Error, duckdb.Error, KeyError, TypeError) as e:
        fail(db, "local_evidence", e)
    try:
        with duckdb.connect(str(root / "focus.duckdb"), read_only=True) as c:
            panel = c.execute(
                "select day,symbol,origin,closing,deliv_per from panel"
            ).df()
        panel["day"] = pd.to_datetime(panel.day)
        q = panel.merge(
            read("equity")[
                [
                    "day",
                    "Symbol",
                    "Close",
                    "delivery_pct",
                    "valid_price",
                    "source_sha256",
                ]
            ],
            how="left",
            left_on=["day", "symbol"],
            right_on=["day", "Symbol"],
            validate="1:1",
        )
        gaps = q[
            q.day.between("2016-01-01", "2024-09-30") & q.origin.ne("Upstox adjusted")
        ].copy()
        gaps["raw_candidate"] = gaps.valid_price.eq(True)
        save(
            "adjusted_gaps",
            "P0",
            "Upstox gaps · raw match audit",
            gaps,
            "focus.duckdb + equity",
            "Raw symbol and session match only. Does not replace adjusted prices.",
        )
        eligible = q[
            q.deliv_per.isna() & q.delivery_pct.notna() & q.valid_price.eq(True)
        ]
        save(
            "delivery_candidates",
            "P0",
            "Extra delivery matches in focus panel",
            eligible,
            "focus.duckdb + equity",
            "Exact date and symbol. ISIN pending. Denominator is all missing panel rows.",
            int(q.deliv_per.isna().sum()),
        )
    except (ValueError, OSError, sqlite3.Error, duckdb.Error, KeyError, TypeError) as e:
        fail(db, "panel_join", e)
