"""Explicit source contracts. Dates describe observations, never publication."""

import io
import json
import re
import zipfile

import numpy as np
import pandas as pd

BASE = "https://raw.githubusercontent.com/marketcalls/india-index-pit-universe/main/"
DATES = {
    "snapshots": "date",
    "intervals": "start",
    "changes": "effective_date",
    "validation": "date",
    "renames": "effective_date",
}
URLS = {
    k: BASE + ("symbol_renames.csv" if k == "renames" else f"broad/{k}/NIFTY50.csv")
    for k in DATES
}
URLS.update(
    pnb_history="https://raw.githubusercontent.com/aswinv90/indian-market-historical-data/main/data/NSE/PNB_NS.parquet",
    action_archive="https://raw.githubusercontent.com/aswinv90/indian-market-historical-data/main/data/CORPORATE_ACTIONS/corporate_actions.csv",
    equity="https://api.kaggle.com/v1/datasets/download/rohanrao/nifty50-stock-market-data",
    flows="https://www.kaggle.com/api/v1/datasets/download/arunkumar237/fii-and-dii-trading-activity-in-india",
    rain="https://api.kaggle.com/v1/datasets/download/rajanand/rainfall-in-india",
    cot="https://publicreporting.cftc.gov/resource/kh3c-gbw2.csv?$where=cftc_contract_market_code='088691'&$limit=5000",
    gold="https://raw.githubusercontent.com/datasets/gold-prices/main/data/monthly.csv",
    fed="https://www.federalreserve.gov/releases/h10/hist/dat00_in.htm",
)
ALT = [
    "AG.PRD.CROP.XD",
    "AG.CON.FERT.ZS",
    "EG.USE.ELEC.KH.PC",
    "AG.YLD.CREL.KG",
    "AG.PRD.FOOD.XD",
    "IS.RRS.GOOD.MT.K6",
    "IS.SHP.GOOD.TU",
]
WB = ALT + [
    "NY.GDP.MKTP.KD.ZG",
    "FP.CPI.TOTL.ZG",
    "NV.IND.MANF.KD.ZG",
    "PA.NUS.FCRF",
    "FI.RES.TOTL.CD",
    "FI.RES.XGLD.CD",
    "FR.INR.LEND",
    "FR.INR.RINR",
    "FS.AST.PRVT.GD.ZS",
    "FM.LBL.BMNY.ZG",
    "NE.EXP.GNFS.KD.ZG",
    "NE.IMP.GNFS.KD.ZG",
    "BN.CAB.XOKA.GD.ZS",
    "BX.KLT.DINV.CD.WD",
    "NY.GDP.DEFL.KD.ZG",
]
URLS.update(
    {
        i: "https://api.worldbank.org/v2/country/IND/indicator/"
        + i
        + "?format=json&per_page=200"
        for i in WB
    }
)

URLS["fed89"] = "https://www.federalreserve.gov/releases/h10/hist/dat89_in.htm"
URLS["fed99"] = "https://www.federalreserve.gov/releases/h10/hist/dat96_in.htm"
URLS["IS.SHP.GOOD.TU"] = URLS["IS.SHP.GOOD.TU"].replace("per_page=200", "per_page=100")
URLS.update(
    {
        f"real{i}": f"https://home.treasury.gov/resource-center/data-chart-center/interest-rates/daily-treasury-rates.csv/{i}/all?type=daily_treasury_real_yield_curve&field_tdr_date_value={i}&page&_format=csv"
        for i in range(2003, pd.Timestamp.now().year + 1)
    }
)


def zipped(raw, name):
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        if z.getinfo(name).file_size > 65000000:
            raise ValueError("oversize CSV")
        return pd.read_csv(io.BytesIO(z.read(name)), encoding="utf-8-sig")


def cash(df):
    # This specific archive transposed month and day where both fit a month.
    d = pd.to_datetime(df.Date, format="%d-%m-%Y")
    df["day"] = d.where(
        d.dt.day > 12, pd.to_datetime(df.Date, format="%m-%d-%Y", errors="coerce")
    )
    df["consistent"] = True
    for key in ["FII", "DII"]:
        delta = (
            df[key + "_Gross_Purchase"]
            - df[key + "_Gross_Sales"]
            - df[key + "_Net_Purchase/Sales"]
        )
        df["consistent"] &= delta.abs() <= 0.011
    return df


def parse(k, raw):
    """Return category, title, licence, observations, nullable expected count."""
    if k == "pnb_history":
        f = pd.read_parquet(io.BytesIO(raw)).reset_index()
        f["day"] = pd.to_datetime(f.Date)
        if not (f.Close.gt(0) & f.Open.gt(0) & f.Volume.ge(0)).all():
            raise ValueError("Invalid PNB quotes")
        return (
            "P0",
            "Aswin V · PNB vendor price history",
            "Check upstream terms",
            f,
            None,
        )
    if k == "action_archive":
        f = pd.read_csv(io.BytesIO(raw), dtype=str)
        f = f.loc[f.Series.eq("EQ")].copy()
        f["day"] = pd.to_datetime(f.Ex_Date, format="%Y-%m-%d")
        if f[["Symbol", "Purpose", "day"]].isna().any().any():
            raise ValueError("Invalid action key")
        return (
            "P0",
            "Aswin V · historical EQ corporate actions · secondary",
            "Check original exchange rights",
            f,
            None,
        )
    if k in DATES:
        f = pd.read_csv(io.BytesIO(raw), dtype=str, keep_default_na=False)
        f["day"] = f[DATES[k]]
        if k == "snapshots" and f.duplicated(["date", "symbol"]).any():
            raise ValueError("duplicate member")
        return (
            "P0",
            "Marketcalls · " + k + " · secondary reconstruction",
            "MIT repository, underlying rights separate",
            f,
            None,
        )
    if k == "equity":
        f = zipped(raw, "NIFTY50_all.csv")
        if not f.Series.eq("EQ").all() or f.duplicated(["Date", "Symbol"]).any():
            raise ValueError("unexpected equity key")
        f["day"] = f.Date
        f["valid_price"] = (
            (f.Low > 0)
            & (f.Volume > 0)
            & f.Open.between(f.Low, f.High)
            & f.Close.between(f.Low, f.High)
        )
        qty = f["Deliverable Volume"]
        f["delivery_pct"] = (100 * qty / f.Volume).where(
            qty.between(0, f.Volume)
            & ((qty / f.Volume - f["%Deliverble"]).abs() <= 0.000051)
            & (f.Volume > 0)
        )
        return (
            "P0",
            "Rohan Rao · raw EQ and delivery · selected symbols",
            "Kaggle CC0 label, upstream rights separate",
            f,
            None,
        )
    if k == "flows":
        f = cash(zipped(raw, "Fii Dii Trading activity.csv"))
        return (
            "P1",
            "Arunkumar237 · FII/DII cash · source units",
            "CC BY-SA 4.0",
            f,
            None,
        )
    if k == "rain":
        f = zipped(raw, "rainfall in india 1901-2015.csv")
        months = [
            "JAN",
            "FEB",
            "MAR",
            "APR",
            "MAY",
            "JUN",
            "JUL",
            "AUG",
            "SEP",
            "OCT",
            "NOV",
            "DEC",
        ]
        f = f.melt(["SUBDIVISION", "YEAR"], months, value_name="mm").dropna()
        f["day"] = pd.to_datetime(
            {
                "year": f.YEAR,
                "month": f.variable.map({v: i + 1 for i, v in enumerate(months)}),
                "day": 1,
            }
        )
        if f.duplicated(["day", "SUBDIVISION"]).any() or (f.mm < 0).any():
            raise ValueError("bad rainfall")
        return (
            "P3",
            "Rajanand · monthly subdivision rainfall (mm)",
            "Review source terms",
            f,
            None,
        )
    if k in WB:
        meta, rows = json.loads(raw)
        if meta["pages"] != 1 or any(
            r["countryiso3code"] != "IND" or r["indicator"]["id"] != k for r in rows
        ):
            raise ValueError("indicator mismatch")
        f = pd.DataFrame(
            [
                {
                    "day": r["date"] + "-01-01",
                    "value": r["value"],
                    "vintage": meta["lastupdated"],
                }
                for r in rows
                if r["value"] is not None
            ]
        )
        return (
            ("P3" if k in ALT else "P1"),
            "World Bank India · " + rows[0]["indicator"]["value"],
            "Check indicator terms",
            f,
            int(f.day.max()[:4]) - int(f.day.min()[:4]) + 1,
        )
    if k == "cot":
        f = pd.read_csv(io.BytesIO(raw), dtype={"cftc_contract_market_code": str})
        if (
            len(f) >= 5000
            or not (
                f.cftc_contract_market_code.eq("088691")
                & f.futonly_or_combined.eq("Combined")
                & f.commodity_name.eq("GOLD")
            ).all()
        ):
            raise ValueError("wrong or truncated COT")
        f["day"] = f.report_date_as_yyyy_mm_dd.str[:10]
        f["managed_net"] = f.m_money_positions_long_all - f.m_money_positions_short_all
        return (
            "P2",
            "CFTC · COMEX gold · combined positions (contracts)",
            "CFTC public reporting",
            f,
            None,
        )
    if k == "gold":
        f = pd.read_csv(io.BytesIO(raw))
        # Pre-1960 rows replicate annual averages across months. Retain once.
        f["period"] = np.where(f.Date.str[:4] < "1960", "year", "month")
        f = f[(f.period == "month") | f.Date.str.endswith("-01")].copy()
        f["day"] = f.Date + "-01"
        if not f.Price.gt(0).all():
            raise ValueError("invalid price")
        return (
            "P2",
            "DataHub · gold USD/troy oz · annual before 1960",
            "ODC-PDDL-1.0 metadata",
            f,
            None,
        )
    if k.startswith("real"):
        f = pd.read_csv(io.BytesIO(raw))
        f["day"] = pd.to_datetime(f.Date, format="%m/%d/%Y")
        if not f.day.dt.year.eq(int(k[4:])).all() or not np.isfinite(f["10 YR"]).all():
            raise ValueError("bad real yield data")
        return (
            "P2",
            "US Treasury · real yield curve (%) " + k[4:],
            "Treasury terms",
            f,
            None,
        )
    if k in ("fed", "fed89", "fed99"):
        if (
            b"Indian rupees per U.S. dollar" not in raw
            and b"INDIA -- SPOT EXCHANGE RATE, RUPEES/US$" not in raw
        ):
            raise ValueError("unexpected currency")
        html = re.sub(r"</?ABBR[^>]*>", "", raw.decode("latin1").replace("&nbsp;", " "))
        f = pd.DataFrame(
            re.findall(
                r">\s*(\d{1,2}-[A-Za-z]{3}-\d\d)\s*</th>\s*<td[^>]*>\s*([\d.]+)\s*</td>",
                html,
            ),
            columns=["date", "inr_per_usd"],
        )
        f["day"] = pd.to_datetime(f.date, format="%d-%b-%y")
        f.inr_per_usd = f.inr_per_usd.astype(float)
        return (
            "P1",
            "Federal Reserve H.10 · INR per USD",
            "Federal Reserve terms",
            f,
            None,
        )
    raise ValueError(k)
