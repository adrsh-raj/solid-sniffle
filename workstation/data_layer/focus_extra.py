"""Optional reference archives. Never populate official EOD or publication timestamps."""

import calendar
import hashlib
from datetime import date

import httpx
import pandas as pd

GH = "https://raw.githubusercontent.com/"
HF = "https://huggingface.co/datasets/AMP4010/Historical_Nifty_50_Constituent_Weights_20Y/resolve/main/"
EXTRAS = {
    "binary.csv": GH
    + "vishalvx/nifty-indices-datasets/HEAD/datasets/nifty50_weights.csv",
    "sectors.csv": HF + "sectors.csv",
    "summary.csv": HF + "summary.csv",
    "weights.csv": HF + "weights.csv",
    "rain17.csv": GH + "harsh26212/rainfall-ml-project/HEAD/Sub_Division_IMD_2017.csv",
    "district.zip": GH
    + "swapnilprasad69/Indian-Agriculture-Data-Analysis/HEAD/ICRISAT-District%20Level%20Data.csv.zip",
    "oni.txt": "https://psl.noaa.gov/data/correlation/oni.data",
    "iod.txt": "https://psl.noaa.gov/gcos_wgsp/Timeseries/Data/dmi.had.long.data",
    "real.csv": "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DFII10",
}


def download(folder):
    with httpx.Client(follow_redirects=True, timeout=35) as client:
        for name, url in EXTRAS.items():
            try:
                r = client.get(url)
                r.raise_for_status()
                if not r.content or r.content.lstrip().startswith(b"<"):
                    raise ValueError("empty or HTML")
                (folder / name).write_bytes(r.content)
            except (httpx.HTTPError, ValueError) as e:
                print(
                    f"{name} refresh failed ({type(e).__name__}). Retaining cache if present."
                )


def matrix(path, binary):
    frame = pd.read_csv(path, index_col="DATE").apply(pd.to_numeric, errors="raise")
    frame.index = pd.to_datetime(frame.index, errors="raise").date
    if (
        frame.empty
        or frame.index.has_duplicates
        or frame.isna().any().any()
        or (frame < 0).any().any()
        or not (frame.gt(0).sum(axis=1) == 50).all()
    ):
        raise ValueError(f"Invalid membership in {path.name}")
    if binary:
        if not frame.isin([0, 1]).all().all():
            raise ValueError("Expected binary roster")
    elif (frame.sum(axis=1).sub(100).abs() > 0.26).any():
        raise ValueError("Expected percentage weights totaling 100")
    return frame.sort_index()


def anchors(folder):
    frames = []
    for name in ("binary.csv", "weights.csv"):
        if (folder / name).exists():
            m = matrix(folder / name, name == "binary.csv")
            a = (
                m.where(m > 0)
                .stack()
                .rename_axis(["anchor_day", "symbol"])
                .reset_index(name="anchor_pct")
            )
            if name == "binary.csv":
                a["anchor_pct"] = float("nan")
            frames.append(a)
    if not frames:
        return
    a = pd.concat(frames, ignore_index=True).drop_duplicates(
        ["anchor_day", "symbol"], keep="last"
    )
    if not a.groupby("anchor_day").size().eq(50).all():
        raise ValueError("Membership mismatch between archives")
    if (folder / "summary.csv").exists():
        summary = pd.read_csv(folder / "summary.csv", index_col="TICKER").sort_index()
        checks = a.groupby("symbol").anchor_day.agg(["min", "max", "size"])
        if (
            not checks.index.equals(summary.index)
            or not (
                checks.astype(str).values
                == summary[["FIRST_DATE", "LAST_DATE", "NONZERO_COUNT"]]
                .astype(str)
                .values
            ).all()
        ):
            raise ValueError("Archive differs from ticker summary")
    a["sector"] = None
    if (folder / "sectors.csv").exists():
        a["sector"] = a.symbol.map(
            pd.read_csv(folder / "sectors.csv", index_col="STOCK").SECTOR
        )
    return a


def climate(path):
    # ONI's January cell covers DJF. Date it at the end of February.
    oni = path.name == "oni.txt"
    for line in path.read_text().splitlines():
        parts = line.split()
        if len(parts) != 13 or not parts[0].isdigit():
            continue
        for i, raw in enumerate(parts[1:]):
            value = float(raw)
            if value <= -90:
                continue
            if not -15 < value < 15:
                raise ValueError("Invalid climate anomaly")
            yr = int(parts[0]) + (i + oni) // 12
            mo = (i + oni) % 12 + 1
            yield (
                "ONI" if oni else "IOD_DMI",
                date(yr, mo, calendar.monthrange(yr, mo)[1]),
                value,
                "C",
                path.name,
                None,
            )


def supplement(db, folder):
    for name, url in EXTRAS.items():
        path = folder / name
        if path.exists():
            db.execute(
                "insert into sources values (?,?,?)",
                [name, url, hashlib.sha256(path.read_bytes()).hexdigest()],
            )
    db.execute(
        "create table anchor_members(anchor_day date,symbol varchar,anchor_pct double,sector varchar)"
    )
    roster = anchors(folder)
    if roster is not None:
        db.append("anchor_members", roster)
    for name in ("oni.txt", "iod.txt"):
        if (folder / name).exists():
            db.append(
                "observations",
                pd.DataFrame(
                    list(climate(folder / name)),
                    columns=["series", "day", "val", "unit", "origin", "available_at"],
                ),
            )
    if (folder / "real.csv").exists():
        db.execute(
            """insert into observations select 'US10Y_REAL',observation_date::date,try_cast(DFII10 as double),'percent','real.csv',null
   from read_csv_auto(?) where isfinite(try_cast(DFII10 as double))""",
            [str(folder / "real.csv")],
        )
    if (folder / "rain17.csv").exists():
        db.execute(
            """insert into observations select 'RAIN/'||trim(SUBDIVISION),last_day(strptime(year::varchar||mon,'%Y%b')),mm::double,'mm','rain17.csv',null
 from (unpivot (select * from read_csv_auto(?) where year>2015) on JAN,FEB,MAR,APR,MAY,JUN,JUL,AUG,SEP,OCT,NOV,DEC into name mon value mm) where try_cast(mm as double)>=0""",
            [str(folder / "rain17.csv")],
        )
    if (folder / "district.zip").exists():
        crops = pd.read_csv(folder / "district.zip")
        if crops.duplicated(["Dist Code", "Year"]).any():
            raise ValueError("Duplicate district year")
        measures = crops.columns[5:]
        crops[measures] = crops[measures].where(crops[measures] >= 0)
        db.register("raw_district", crops)
        db.execute("""create table district_crops as from raw_district;
   insert into observations select 'CROP/ICRISAT/'||"State Name"||'/'||split_part(crop,' ',1),make_date(year,12,31),sum(amount),'1000 tons','district.zip',null
   from (unpivot district_crops on "RICE PRODUCTION (1000 tons)","WHEAT PRODUCTION (1000 tons)" into name crop value amount) group by all""")
        db.unregister("raw_district")
    db.execute("""insert into observations
 select 'RATIO_GOLD_BRENT',g.day,g.val/b.val,'bbl/oz','GOLD + brent.csv',null from observations g join observations b using(day)
 where g.series='GOLD' and b.series='BRENT_SPOT' and b.val>0 and g.val>0
 union all select 'GOLD_HISTORICAL_ANNUAL',make_date(left(Date,4)::int,12,31),max(Price),'USD/oz','g.csv',null
 from src_g where Date<'1960-01' group by left(Date,4) having count(distinct Price)=1 and count(*)=12""")


def drift(db, rows, day, special):
    """Estimate only across a stable basket and uninterrupted observed closes."""
    if len(rows) != 50 or any(r["anchor_pct"] is None for r in rows):
        return
    anchor = rows[0]["anchor_day"]
    if anchor >= day or (day - anchor).days > 40:
        return
    prices = {}
    ids = {}
    for (session,) in db.execute(
        "select day from idx where day between ? and ? order by day", [anchor, day]
    ).fetchall():
        if special(session):
            return
        bars = db.execute(
            "select symbol,closing,iid,origin,ex_events from panel where day=?",
            [session],
        ).fetchall()
        if len(bars) != 50 or {b[0] for b in bars} != {r["symbol"] for r in rows}:
            return
        for symbol, px, iid, origin, events in bars:
            if (
                not px
                or px <= 0
                or not iid
                or not origin
                or events
                or ids.setdefault(symbol, (iid, origin)) != (iid, origin)
            ):
                return
        prices[session] = {b[0]: b[1] for b in bars}
    if anchor not in prices or day not in prices:
        return
    amounts = [
        r["anchor_pct"] * prices[day][r["symbol"]] / prices[anchor][r["symbol"]]
        for r in rows
    ]
    total = sum(amounts)
    for row, amount in zip(rows, amounts, strict=True):
        row["estimated_pct"] = 100 * amount / total
