"""Nifty 50 and gold research data only. Separates vendor files from reconstructions."""

import argparse
import csv
import hashlib
import json
import math
import os
import re
import shutil
import tempfile
from collections import defaultdict
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal
from urllib.parse import quote

import duckdb
import httpx
from fastapi import APIRouter, HTTPException

from .. import data
from .focus_extra import EXTRAS, download, drift, supplement

router = APIRouter(prefix="/api/focus")
START = "1996-04-22"
IND = "aswinv90/indian-market-historical-data/HEAD/data/"
REMOTE = {
    "m.csv": "aditya-jha/nse-historical-membership/HEAD/index_history/data/index_membership_history.csv",
    "monthly.csv": "prathmeshgupta/nifty-pit-universe/HEAD/output/pit_nifty_50.csv",
    "history.xlsx": "BKKB20/nse-index-history/HEAD/NSE_INDEX_HISTORY_FINAL_V3.xlsx",
    "g.csv": "datasets/gold-prices/HEAD/data/monthly.csv",
    "imd.parquet": "sayantan-aquacarta/rainfall-pipeline/HEAD/data/rainfall.parquet",
    "rain.csv": "rajiv8/Rainfall-Prediction/HEAD/rainfall in india 1901-2015.csv",
    "crops.csv": "Vasanth4321/India-Agriculture-Crop-Analysis/HEAD/data/India Agriculture Crop Production.csv",
    "temp.csv": "datasets/global-temp/HEAD/data/monthly.csv",
    "co2.csv": "datasets/co2-ppm/HEAD/data/co2-mm-mlo.csv",
    "solar.csv": "vincentarelbundock/Rdatasets/HEAD/csv/datasets/sunspot.month.csv",
    "vix.csv": "datasets/finance-vix/HEAD/data/vix-daily.csv",
    "brent.csv": "datasets/oil-prices/HEAD/data/brent-daily.csv",
    "goldD.csv": "tohaitrieu/market-history/HEAD/data/commodities/GOLD/GOLD-D1.csv",
    "pq0.parquet": IND + "INDICES/NIFTY_50.parquet",
    "pq1.parquet": IND + "COMMODITIES/GOLD_INR.parquet",
    "HDFC.csv": "Ram9219/NIFTY-50-Stock-Market-Data-2000---2022-/HEAD/HDFC.csv",
    **{
        f"eq_{s}.parquet": IND + f"NSE/{s}_NS.parquet"
        for s in ("ZEEL", "SAMMAANCAP", "UNITDSPR")
    },
}


def url(key):
    return "https://raw.githubusercontent.com/" + quote(REMOTE[key])


def refresh(folder):
    import pandas as pd

    folder.mkdir(parents=True, exist_ok=True)
    with httpx.Client(timeout=80) as client:
        for name in REMOTE:
            print("Fetching", name, flush=True)
            r = client.get(url(name))
            r.raise_for_status()
            f = folder / name
            f.write_bytes(r.content)
            if name == "m.csv":
                df = pd.read_csv(f)
                df.loc[df.index_name == "Nifty 50"].to_csv(f, index=False)
            if name == "history.xlsx":
                # Read only the Nifty 50 flat list. Other indices are not imported.
                from xml.etree import ElementTree
                from zipfile import ZipFile

                with ZipFile(f) as z, (folder / "early.csv").open("w") as out:
                    w = csv.writer(out)
                    w.writerow(["day", "symbol"])
                    with z.open("xl/worksheets/sheet4.xml") as sheet:
                        for _, row in ElementTree.iterparse(sheet):
                            if row.tag.endswith("}row"):
                                values = ["".join(c.itertext()) for c in row]
                                if len(values) == 3 and values[1] == "NIFTY 50":
                                    w.writerow([values[0], values[2]])
                                row.clear()
            if name == "crops.csv":
                df = pd.read_csv(f).dropna(subset=["Production"])
                df.groupby(
                    ["Year", "Crop", "Production Units"], as_index=False
                ).Production.sum().rename(columns={"Production Units": "Unit"}).to_csv(
                    f, index=False
                )


def equity_files(folder):
    with (folder / "m.csv").open() as f:
        return sorted(
            {"NESTLEIND"}
            | {
                r["symbol"]
                for r in csv.DictReader(f)
                if r["valid_from"] < "2016"
                and re.fullmatch("[A-Z0-9&-]+", r["symbol"])
                and r["symbol"] not in ("HDFC", "MCDOWELL-N", "ZEEL")
            }
        )


def older_prices(folder):
    with httpx.Client(timeout=45) as client:
        for symbol in equity_files(folder):
            path = folder / f"eq_{symbol}.parquet"
            if path.exists():
                continue
            response = client.get(
                "https://raw.githubusercontent.com/" + IND + f"NSE/{symbol}_NS.parquet"
            )
            if response.status_code == 404:
                print("Missing vendor history", symbol, flush=True)
                continue
            response.raise_for_status()
            path.write_bytes(response.content)


# Effective start, listing, exclusive end and exchange notice. These securities
# can temporarily sit alongside the 50 ordinary constituents.
SPINOFFS = [
    ("JIOFIN", "2023-07-20", "2023-08-21", "2023-09-07", "05092023"),
    ("ITCHOTELS", "2025-01-06", "2025-01-29", "2025-02-10", "06022025_1"),
    ("TMCV", "2025-10-14", "2025-11-12", "2025-11-17", "13112025"),
    ("KWIL", "2025-12-05", "2026-02-16", "2026-02-24", "20022026_1"),
]


def extra_lines(day):
    return [
        {
            "entity": name,
            "from_day": start,
            "listing": listed,
            "until_exclusive": end,
            "state": "PRE-LISTING" if day.isoformat() < listed else "LISTED",
            "notice": NSE + "/Press_Release/ind_prs" + notice + ".pdf",
        }
        for name, start, listed, end, notice in SPINOFFS
        if start <= day.isoformat() < end
    ]


def weights(path):
    """User-supplied EOD evidence, structurally checked, never auto-certified."""
    result = []
    counts = defaultdict(list)
    seen = set()
    with path.open(encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            day = date.fromisoformat(r["day"])
            stamp = datetime.fromisoformat(r["available_at"])
            isin = r["isin"].strip()
            symbol = r["symbol"].strip()
            pct = float(r["weight_pct"])
            if (
                day.isoformat() < START
                or day > date.today()
                or not stamp.tzinfo
                or stamp < datetime.fromisoformat(f"{day}T15:30:00+05:30")
                or stamp > datetime.now(UTC)
                or not re.fullmatch("IN[A-Z0-9]{9}[0-9]", isin)
                or not symbol
                or not 0 < pct <= 100
                or not r["source"].strip()
                or (day, isin) in seen
                or (day, symbol) in seen
            ):
                raise ValueError(f"Invalid or duplicate EOD row on {day}")
            seen.update([(day, isin), (day, symbol)])
            counts[day].append(pct)
            result.append((day, symbol, isin, pct, stamp, r["source"]))
    if not counts or any(
        len(v) != 50 or abs(math.fsum(v) - 100) > 0.05 for v in counts.values()
    ):
        raise ValueError(
            "Expected 50 distinct members and 100% +/- 0.05 pp per day. Exceptional demerger days require manual review."
        )
    return result


def load_sources(db, folder):
    for name in [*REMOTE, "early.csv"]:
        path = folder / name
        if not path.is_file():
            raise ValueError(f"Missing {name}. Run focus --sync")
        db.execute(
            "insert into sources values (?,?,?)",
            [
                name,
                url(name if name != "early.csv" else "history.xlsx"),
                hashlib.sha256(path.read_bytes()).hexdigest(),
            ],
        )
        if name.endswith(".xlsx"):
            continue
        table = "src_" + path.stem
        reader = (
            db.read_parquet(str(path))
            if name.endswith("parquet")
            else db.read_csv(str(path), sample_size=-1)
        )
        reader.create_view(table)
    db.execute("""
 create table members as select symbol,cast(valid_from as date) since_day,cast(valid_to as date) until_day,source_url,notes
 from src_m where index_name='Nifty 50';
 create table early_audit as select * from src_early;
 create table proxy as select as_of_date,isin,company_name,industry,benchmark_weight_pct as proxy_pct,pit_available_date as assumed_release from src_monthly where index_name='NIFTY_50';
 create table changes as
 select since_day as effective_day, symbol, 'IN' as action,source_url evidence from members where since_day>date '2014-01-01'
 union all select until_day,symbol,'OUT',notes from members where until_day is not null;
 create table idx as select Date::date as day, Close as px,'pq0.parquet' as origin from src_pq0 where Date<'2016-01-01';
 create table quotes(day date,symbol varchar,iid varchar,opening double,closing double,volume double,origin varchar);
 insert into quotes select Date::date,'HDFC',NULL,Open,Close,Volume,'HDFC.csv' from src_HDFC where Date>='2014-01-01';
 create temp view rainfall as select * from src_imd where level='subdivision' qualify row_number() over(partition by subdivision,date order by scraped_at desc)=1;
 create table observations(series varchar,day date,val double,unit varchar,origin varchar,available_at timestamptz);
 insert into observations
 select 'GOLD_WORLD_MONTHLY',last_day(cast(Date||'-01' as date)),Price,'USD/oz','g.csv',null from src_g where Date>='1960-01'
 union all select 'GOLD_INDIA_24K',Date::date,Gold_24K_10g,'INR/10g','pq1.parquet',null from src_pq1
 union all select 'GOLD_D1_VENDOR',Time::date,Close,'vendor quote','goldD.csv',null from src_goldD
 union all select 'BRENT_SPOT',Date,Price,'USD/bbl','brent.csv',null from src_brent
 union all select 'VIX',Date,Close,'index','vix.csv',null from src_vix
 union all select 'SUNSPOTS',last_day(date '1749-01-01'+cast(rownames-1 as integer)*interval '1 month'),value,'count','solar.csv',null from src_solar
 union all select 'CO2_MAUNA_LOA',last_day(cast(Date||'-01' as date)),Average,'ppm','co2.csv',null from src_co2 where Average>0
 union all select 'TEMP_ANOMALY',last_day(cast(Year||'-01' as date)),Mean,'C anomaly','temp.csv',null from src_temp where Source='GCAG'
 union all select 'CROP/'||Crop||'/'||Unit,make_date(cast(left(Year,4) as int)+1,6,30),Production,Unit,'crops.csv',null from src_crops
 union all select 'RAIN_DAILY/'||subdivision,date::date,day_actual_mm,'mm','imd.parquet',null from rainfall where day_actual_mm>=0
 union all select 'RAIN_DEPARTURE/'||subdivision,date::date,day_departure_pct,'percent','imd.parquet',null from rainfall where day_normal_mm>0 and day_departure_pct is not null
 union all select 'RAIN/'||SUBDIVISION,last_day(strptime(year::varchar||mon,'%Y%b')) as day,cast(mm as double),'mm','rain.csv',null
 from (unpivot src_rain on JAN,FEB,MAR,APR,MAY,JUN,JUL,AUG,SEP,OCT,NOV,DEC into name mon value mm) where try_cast(mm as double)>=0;
 """)
    for s in ("ZEEL", "SAMMAANCAP", "UNITDSPR"):
        db.execute(
            f"insert into quotes select Date::date,'{s}',NULL,Open,Close,Volume,'eq_{s}.parquet' from src_eq_{s} where Date>='2014-01-01'"
        )
    db.execute(
        "update quotes set symbol='MCDOWELL-N' where symbol='UNITDSPR' and day<date '2024-06-07'"
    )
    db.execute(
        "insert into sources values ('UNITDSPR rename','https://nsearchives.nseindia.com/content/circulars/CML62353.pdf',NULL)"
    )
    for symbol in equity_files(folder):
        path = folder / f"eq_{symbol}.parquet"
        if path.exists():
            db.execute(
                "insert into sources values(?,?,?)",
                [
                    path.name,
                    "https://raw.githubusercontent.com/"
                    + IND
                    + f"NSE/{symbol}_NS.parquet",
                    hashlib.sha256(path.read_bytes()).hexdigest(),
                ],
            )
            db.execute(
                "insert into quotes select Date::date,?,NULL,Open,Close,Volume,? from read_parquet(?) where Date>='2014-01-01'",
                [symbol, path.name, str(path)],
            )
    if db.execute("select count(*) from early_audit").fetchone()[0] < 500:
        raise ValueError("Early archive schema changed")
    check_members(db)


def check_members(db):
    bad = db.execute("""with bounds as (select since_day d from members union select until_day from members where until_day is not null)
 select d from bounds left join members on d>=since_day and (until_day is null or d<until_day)
 group by d having count(symbol)<>50 or count(distinct symbol)<>50""").fetchall()
    if bad or not db.execute("select count(*) from members").fetchone()[0]:
        raise ValueError(f"Roster conflicts {bad[:5]}")


def catalog(db, root):
    db.execute(
        "attach '"
        + str((root / "catalog.duckdb").resolve()).replace("'", "''")
        + "' as cat (read_only)"
    )
    paths = [
        r[0]
        for r in db.execute(
            """select distinct parquet_path from cat.market_bars_catalog where timeframe='1d' and ((segment='NSE_EQ' and symbol in (select symbol from members union select symbol from eod)) or symbol='NIFTY50_IDX' or (segment='MCX_FO' and symbol like 'GOLD%'))"""
        ).fetchall()
    ]
    db.read_parquet(paths, union_by_name=True, hive_partitioning=False).create_view(
        "allbars"
    )
    db.execute("""
 create temp view bars_local as select timezone('Asia/Kolkata',timestamp)::date as day,* from allbars;
 insert into idx select day,close,'NSE_INDEX' from bars_local where instrument_id='NSE_INDEX|Nifty 50' and day>='2016-01-01';
 insert into quotes select day,symbol,instrument_id,open,close,volume,'Upstox adjusted' from bars_local where instrument_id like 'NSE_EQ|%' and symbol in (select symbol from members union select symbol from eod);
 insert into observations select symbol,day,close,'contract quote','MCX',available_at from bars_local where instrument_id like 'MCX_FO|%' and symbol like 'GOLD%';
 insert into observations select series_id,observation_date,value,unit,source_id,greatest(available_at::timestamptz,fetched_at::timestamptz,first_seen_at::timestamptz) from cat.macro_observations
 where quality_disposition='VALID' and source_id in ('yahoo_gold','fred_DGS10','fred_DEXINUS','fred_DTWEXBGS','yahoo_dxy','fred_DCOILBRENTEU') and available_at is not null;
 insert into observations select 'FLOW/'||investor_category||'/'||frequency,session_date,net_cr,'INR crore',source,case when quality_disposition='VALID' then greatest(available_at::timestamptz,fetched_at::timestamptz) end from cat.fii_dii_cash_flows;
 insert into observations select 'NIFTY50/'||metric,session_date,v,'ratio or %',source,case when quality_disposition='VALID' then greatest(available_at::timestamptz,fetched_at::timestamptz) end from (unpivot cat.index_valuations on pe,pb,div_yield into name metric value v) where index_name='NIFTY 50';
 create table delivery as select date::date as day,symbol,deliv_per,available_at from cat.delivery_daily where series='EQ' and symbol in (select symbol from members);
 create table actions as select a.* from cat.corporate_actions a where a.symbol in (select symbol from members);
 create table micro as select replace(key,'fundamentals:','') isin,json_extract_string(payload_json,'$.ingested_at') received,payload_json from cat.reference_configs where key like 'fundamentals:%';
 create table stock as select * from quotes where closing>0 and isfinite(closing) qualify row_number() over(partition by day,symbol order by iid is null,origin)=1;
 drop table quotes;
 create unique index idx_day on idx(day);
 """)


NSE = "https://www.niftyindices.com"


def index_archive(folder):
    """Optional annual public price index downloads. No inferred sessions."""
    with httpx.Client(
        timeout=30, headers={"Referer": NSE + "/reports/historical-data"}
    ) as client:
        for year in range(1996, 2008):
            start = "22 Apr 1996" if year == 1996 else f"01 Jan {year}"
            body = {
                "name": "NIFTY 50",
                "startDate": start,
                "endDate": f"31 Dec {year}",
                "indexName": "NIFTY 50",
            }
            r = client.post(
                NSE + "/Backpage.aspx/getHistoricaldatatabletoString",
                json={"cinfo": json.dumps(body)},
            )
            r.raise_for_status()
            records = r.json()["d"]
            if isinstance(records, str):
                records = json.loads(records)
            prices = {}
            for item in records:
                day = datetime.strptime(item["HistoricalDate"], "%d %b %Y").date()
                price = float(item["CLOSE"])
                if (
                    day.year != year
                    or day.isoformat() < START
                    or item["INDEX_NAME"].strip().upper() != "NIFTY 50"
                    or day in prices
                    or not 0 < price < 1e7
                ):
                    raise ValueError(f"Invalid NSE record {day}")
                prices[day] = price
            if not prices:
                raise ValueError(f"Missing NSE index {year}")
            with (folder / f"index-{year}.csv").open("w") as f:
                writer = csv.writer(f)
                writer.writerow(["day", "px"])
                writer.writerows(sorted(prices.items()))


def build(root, folder, eod=None):
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as td:
        target = Path(td) / "focus.duckdb"
        with closing(duckdb.connect(str(target))) as db:
            db.execute("""set timezone='Asia/Kolkata';set enable_progress_bar=false;create table sources(file varchar,url varchar,sha varchar);
   create table eod(day date,symbol varchar,isin varchar,weight_pct double,available_at timestamptz,source varchar,primary key(day,isin));""")
            if (root / "focus.duckdb").exists():
                with closing(
                    duckdb.connect(str(root / "focus.duckdb"), read_only=True)
                ) as old:
                    saved = old.execute("from eod").df()
                    if not saved.empty:
                        db.append("eod", saved)
            if eod:
                db.executemany("insert into eod values (?,?,?,?,?,?)", weights(eod))
            load_sources(db, folder)
            catalog(db, root)
            extra_gold = folder / "gold_updates.csv"
            if extra_gold.exists():
                db.execute(
                    "insert into sources values (?,?,?)",
                    [
                        extra_gold.name,
                        "https://finance.yahoo.com/quote/GC%3DF/history/",
                        hashlib.sha256(extra_gold.read_bytes()).hexdigest(),
                    ],
                )
                db.execute(
                    """insert into observations select 'GOLD',day::date,price,'USD per toz','gold_updates.csv',received::timestamptz from read_csv_auto(?) where price>0 and isfinite(price) and day not in (select day from observations where series='GOLD')""",
                    [str(extra_gold)],
                )
            supplement(db, folder)
            for f in sorted(folder.glob("index-????.csv")):
                db.execute(
                    "insert into sources values (?,?,?)",
                    [
                        f.name,
                        NSE + "/reports/historical-data",
                        hashlib.sha256(f.read_bytes()).hexdigest(),
                    ],
                )
                db.execute(
                    "insert into idx select day,px,'NSE archive' from read_csv_auto(?) where day not in (select day from idx)",
                    [str(f)],
                )
            db.execute("""
   create table panel as
   with roster as (
    select day,symbol,isin,weight_pct,available_at,source,'IMPORTED_EOD' as kind from eod
    union all
    select i.day,m.symbol,NULL,NULL,NULL,m.source_url,'RECONSTRUCTED' from idx i join members m on i.day>=m.since_day and (m.until_day is null or i.day<m.until_day)
    where i.day not in(select day from eod) and i.day<=current_date)
   select r.*,s.iid,s.opening,s.closing,s.volume,s.origin,d.deliv_per,d.available_at as delivery_available,
   coalesce(a.n,0) as ex_events
   from roster r left join stock s on s.day=r.day and s.symbol=r.symbol and (r.isin is null or s.iid='NSE_EQ|'||r.isin)
   left join delivery d on d.day=r.day and d.symbol=r.symbol
   left join (select instrument_id,ex_date::date event_day,count(*) n from actions group by all) a on a.instrument_id=s.iid and a.event_day=r.day;
   create unique index observation_key on observations(series,origin,day);
   create table unusual as
    with base as (select series,day,val,unit,origin,
    lag(val) over(partition by series,origin order by day) prior_val,
    avg(val) over hist as baseline,stddev_samp(val) over hist as spread,count(*) over hist as samples
    from observations where series like 'RAIN/%' or series like 'CROP/%' or series in ('SUNSPOTS','TEMP_ANOMALY','CO2_MAUNA_LOA','VIX','BRENT_SPOT','ONI','IOD_DMI')
    window hist as (partition by series,origin,month(day) order by day rows between 10 preceding and 1 preceding))
    select series,origin,day,case when samples>=5 and spread>0 then (val-baseline)/spread end as trailing_z,
    case when series like 'CROP/%' and prior_val>0 then 100*(val/prior_val-1) end as crop_change_pct from base;
   create view session_factors as
   with calendar as (select day from idx union select day from observations where series='GOLD'),
   series_names as (select distinct series,origin from observations),
   grid as (select * from calendar cross join series_names)
   select g.day,g.series,g.origin,o.day as observed,o.val,o.unit,o.available_at,
   coalesce(o.available_at<=g.day+interval '16 hours',false) as received_at_cutoff
   from grid g asof join observations o on g.series=o.series and g.origin=o.origin and g.day>=o.day;
   create view received_factors as select * from session_factors where received_at_cutoff;
   create unique index panel_key on panel(day,symbol);
   create table coverage as select series,unit,origin,min(day) as first_day,max(day) as last_day,count(*) as records from observations group by all;
   create table build_info as select current_timestamp as built;
   """)
            from .issuer_ledger import fill_panel
            fill_panel(root,db)
            if db.execute("select count(*) from panel").fetchone()[0] == 0:
                raise ValueError("Empty membership history")
        os.replace(target, root / "focus.duckdb")


def rows(db, sql, params=()):
    r = db.execute(sql, params)
    fields = [x[0] for x in r.description]
    return [dict(zip(fields, line)) for line in r.fetchall()]


def snapshot(db, day, asset):
    if day > date.today():
        raise ValueError("Future session")
    result = {
        "asset": asset,
        "date": day,
        "mode": "RESEARCH ONLY",
        "built": db.execute("select built from build_info").fetchone()[0],
    }
    result["latest"] = default_day(db, asset)
    result["coverage"] = rows(
        db,
        """select * from coverage where series not like 'RAIN%' and series not like 'CROP/%'
 union all select split_part(series,'/',1), 'multiple',origin,min(first_day),max(last_day),sum(records) from coverage where series like 'RAIN%' or series like 'CROP/%' group by 1,3 order by 1""",
    )
    result["factors"] = rows(
        db,
        """select series,day,val,unit,origin,available_at,?::date-day as age_days,trailing_z,crop_change_pct,
 case when available_at<= ?::date+interval '16 hours' then 'RECEIVED' else 'REFERENCE ONLY' end as status
 from observations left join unusual using(series,day,origin) where day<=? and val is not null and isfinite(val)
 qualify row_number() over(partition by series,origin order by day desc,available_at desc)=1 order by series""",
        [day, day, day],
    )
    result["sources"] = rows(db, "from sources order by file")
    if asset == "gold":
        result["prices"] = rows(
            db,
            """select series,day,val,unit,origin from observations where day=? and series like 'GOLD%' order by series""",
            [day],
        )
        return result
    if db.execute(
        "select count(*) from information_schema.tables where table_name='anchor_members'"
    ).fetchone()[0]:
        result["anchors"] = rows(
            db,
            """select * from anchor_members where anchor_day=(select max(anchor_day) from anchor_members where anchor_day between ?::date-40 and ?) order by anchor_pct desc,symbol""",
            [day, day],
        )
        drift(db, result["anchors"], day, extra_lines)
        result["anchor_history"] = rows(
            db,
            "select min(anchor_day) first_day,max(anchor_day) last_day,count(distinct anchor_day) snapshots,count(distinct anchor_day) filter(where anchor_pct is not null) weighted from anchor_members",
        )[0]
    result["special_lines"] = extra_lines(day)
    result["financials"] = rows(
        db,
        """select p.symbol,m.isin,m.received,json_extract(m.payload_json,'$.sections.income_statement') as quarterly_json from micro m join panel p on p.iid='NSE_EQ|'||m.isin where p.day=? and try_cast(m.received as timestamptz)<=?::date+interval '16 hours'""",
        [day, day],
    )
    result["index"] = rows(db, "from idx where day=?", [day])
    result["members"] = rows(db, "from panel where day=? order by symbol", [day])
    from .issuer_ledger import panel_evidence
    result["ownership"]=panel_evidence(data.ROOT,day,result["members"])
    result["changes"] = rows(
        db,
        "from changes where effective_day=(select max(effective_day) from changes where effective_day<=?) order by action,symbol",
        [day],
    )
    result["change_log"] = rows(
        db,
        "from changes where effective_day<=? order by effective_day desc,action,symbol",
        [day],
    )
    result["monthly_proxy"] = rows(
        db,
        "from proxy where as_of_date=(select max(as_of_date) from proxy where as_of_date<=?) order by proxy_pct desc",
        [day],
    )
    result["audit"] = rows(
        db,
        "select day,count(*) as names from early_audit where day<=? group by day order by day desc limit 1",
        [day],
    )
    result["history"] = rows(
        db,
        """select min(day) as first_day,max(day) as last_day,count(*) as sessions,count(*) filter(where priced=50) as full_prices,count(*) filter(where weighted=50) as weighted_sessions from (select day,count(closing) priced,count(weight_pct) weighted from panel group by day)""",
    )[0]
    return result


def default_day(db, asset):
    if asset == "gold":
        last = db.execute(
            "select max(day) from observations where series='GOLD'"
        ).fetchone()[0]
        if last:
            return last
    return db.execute("select max(day) from idx").fetchone()[0]


@router.get("")
def view(day: date | None = None, asset: Literal["nifty50", "gold"] = "nifty50"):
    path = Path(data.ROOT) / "focus.duckdb"
    if not path.exists():
        raise HTTPException(404, "Run bash start-quantdesk.sh focus --sync first")
    try:
        with closing(duckdb.connect(str(path), read_only=True)) as db:
            db.execute("set timezone='Asia/Kolkata'")
            from .nse_evidence import enrich
            return enrich(data.ROOT,snapshot(db, day or default_day(db, asset), asset))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


def main():
    parser = argparse.ArgumentParser(
        description="Nifty 50 and gold data. No trading or simulation."
    )
    parser.add_argument("--day", type=date.fromisoformat)
    parser.add_argument("--asset", choices=["nifty50", "gold"], default="nifty50")
    parser.add_argument(
        "--eod",
        type=Path,
        help="Add complete daily weights from a supplied historical file",
    )
    parser.add_argument(
        "--sync", action="store_true", help="Refresh public archives and rebuild"
    )
    parser.add_argument(
        "--index-archive",
        action="store_true",
        help="Fetch public 1996-2007 index levels from NSE",
    )
    parser.add_argument(
        "--older-prices",
        action="store_true",
        help="Fetch extended equity history for 2014-15 members and NESTLEIND",
    )
    parser.add_argument(
        "--build", action="store_true", help="Rebuild from local sources"
    )
    parser.add_argument(
        "--export", type=Path, help="Output full research snapshot JSON"
    )
    parser.add_argument(
        "--supplement",
        action="store_true",
        help="Refresh optional reference archives, including AMP4010",
    )
    parser.add_argument("--anchor-file", type=Path, help="Local AMP4010 weights.csv")
    args = parser.parse_args()
    root = Path(data.ROOT)
    folder = root / "focus_sources"
    if (
        args.sync
        or args.supplement
        or args.anchor_file
        or args.index_archive
        or args.build
        or args.eod
        or args.older_prices
    ):
        root.mkdir(exist_ok=True, parents=True)
        if args.sync or args.supplement or args.anchor_file:
            with tempfile.TemporaryDirectory(dir=root) as temp:
                stage = Path(temp)
                if args.sync:
                    refresh(stage)
                else:
                    shutil.copytree(folder, stage, dirs_exist_ok=True)
                for name in (*EXTRAS, "gold_updates.csv"):
                    if (folder / name).exists():
                        shutil.copy(folder / name, stage)
                if args.supplement:
                    download(stage)
                if args.anchor_file:
                    shutil.copy(args.anchor_file, stage / "weights.csv")
                for f in folder.glob("index-????.csv"):
                    shutil.copy(f, stage)
                for f in folder.glob("eq_*.parquet"):
                    if not (stage / f.name).exists():
                        shutil.copy(f, stage)
                if args.older_prices:
                    older_prices(stage)
                if args.index_archive:
                    index_archive(stage)
                build(root, stage, args.eod)
                folder.mkdir(exist_ok=True)
                for f in stage.iterdir():
                    os.replace(f, folder / f.name)
        else:
            if args.older_prices:
                older_prices(folder)
            if args.index_archive:
                index_archive(folder)
            build(root, folder, args.eod)
    if not (root / "focus.duckdb").exists():
        parser.error("Run focus --sync")
    with closing(duckdb.connect(str(root / "focus.duckdb"), read_only=True)) as db:
        db.execute("set timezone='Asia/Kolkata'")
        day = args.day or default_day(db, args.asset)
        from .nse_evidence import enrich
        report = enrich(root,snapshot(db, day, args.asset))
        if args.export:
            with args.export.open("x") as f:
                json.dump(report, f, default=str, indent=2, allow_nan=False)
        if not args.day:
            report = {
                k: v
                for k, v in report.items()
                if k
                in ("anchor_history", "history", "date", "mode", "coverage", "built")
            }
        print(json.dumps(report, default=str, indent=2, allow_nan=False))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, httpx.HTTPError, duckdb.Error, ImportError) as exc:
        raise SystemExit(f"Focus data operation stopped: {exc}") from exc
