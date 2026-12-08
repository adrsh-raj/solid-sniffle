"""Read a saved peer-pod study in the terminal or on localhost."""
import argparse
import csv
from getpass import getpass
import os
import re
from urllib.error import HTTPError
import hashlib
import io
import sqlite3
import sys
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from urllib.parse import urlsplit, unquote, quote, parse_qs

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))
from quantdesk.data import credentials, universe
from quantdesk import market_replay

STORE = ROOT / "private-data"
MENU = {"holdout":"Holdout", "development":"Development", "nifty200":"Nifty 200",
        "upstox":"Upstox candles", "commodity":"MCX gold", "currency":"NSE currency"}


HEADERS = ("Strategy", "Net return", "Max DD", "Sharpe", "Round trips", "Decision")
STYLE = """
:root{color-scheme:dark;font-family:Inter,system-ui,sans-serif;color:#e8eff1;background:#10191c}
body{max-width:1060px;margin:6vh auto;padding:0 4vw}header{border-bottom:1px solid #456066;padding-bottom:20px}
h1{font-size:clamp(30px,5vw,56px);letter-spacing:-.04em;margin:.2em 0}p{color:#bdcccf}
nav{display:flex;gap:12px;margin:28px 0}a{color:#a1dad2;padding:8px 12px;border:1px solid #456066;border-radius:4px}
a[aria-current=page]{background:#bae5dc;color:#102323}section{overflow-x:auto}table{width:100%;border-collapse:collapse}
td,th{text-align:right;padding:14px 8px;border-bottom:1px solid #344447;white-space:nowrap;font-variant-numeric:tabular-nums}
td:first-child,th:first-child{text-align:left}th{font-size:13px;color:#b9cacc}footer{margin:28px 0;color:#b9cacc}
"""


def rows(report, phase):
    for name, result in report["results"][phase].items():
        sharpe = result["sharpe"]
        yield (name.replace("_", " ").title(), f'{result["net_return"]:.2%}',
               f'{result["max_drawdown"]:.2%}', "—" if sharpe is None else f"{sharpe:.2f}",
               str(result["symbol_round_trips"]), result.get("decision", "—"))


def fetch_candles(db, keys, start, end):
    token = credentials.access_token()
    if not token and sys.stdin.isatty():
        token = getpass("Upstox access token (saved for future fetches): ").strip()
        credentials.save_token(token)
    try:
        report = market_replay.upstox_report(db, keys, start, end, 5)
        empty = []
        for key, item in report.items():
            if item.get("status") == "no_candles":
                empty.append(key)
                print(f"No candles: {key} ({start} to {end})")
            elif item.get("status") == "short_history":
                print(f"Short history: {key} ({item['observations']} bars saved)")
        available = len(report) - len(empty)
        if not available:
            raise ValueError(f"No candles available for any of {len(report)} requested instruments")
        print(f"Upstox receipts ready: {available}/{len(report)} instruments with candles; {len(empty)} empty.")
    except HTTPError as exc:
        with exc:
            raw = exc.read(16384)
        try:
            payload = json.loads(raw)
        except (UnicodeDecodeError, ValueError):
            payload = None
        details = []
        if isinstance(payload, dict):
            errors = payload.get("errors")
            items = [payload] + (errors[:3] if isinstance(errors, list) else [])
            for item in items:
                if not isinstance(item, dict):
                    continue
                code = str(item.get("errorCode") or item.get("error_code") or "")
                message = item.get("message") or item.get("error_description") or item.get("error")
                parts = [code] if re.fullmatch(r"UDAPI[0-9]+", code) else []
                if isinstance(message, str) and message.strip():
                    if token:
                        message = message.replace(token, "[redacted]")
                    message = re.sub(r"[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", "[redacted]", message)
                    parts.append(ascii(" ".join(message.split())[:220]))
                if parts:
                    details.append(" ".join(parts))
        if not details:
            kind = "JSON" if payload is not None else ("non-JSON" if raw.strip() else "empty")
            details.append(f"{kind} response without an Upstox error code; cause unconfirmed")
        for header in ("x-request-id", "x-amzn-requestid", "cf-ray"):
            value = (exc.headers or {}).get(header, "")
            if re.fullmatch(r"[a-zA-Z0-9:-]{6,100}",value) and value != token:
                details.append(f"{header}={value}")
        raise ValueError(f"Upstox historical candles HTTP {exc.code}: " + " | ".join(details)) from None


def market_view(tab, instrument=None):
    if tab == "nifty200":
        path = STORE / "nifty200.sqlite"
        with sqlite3.connect(path.as_uri()+"?mode=ro", uri=True) as db:
            out = io.StringIO()
            universe.export(db, "official", out)
            members = list(csv.DictReader(io.StringIO(out.getvalue())))
        return ("Official membership observed " + members[0]["observed_at"],
                ("Stock", "Industry", "Upstox key"), [(m["symbol"],m["industry"],m["instrument_key"]) for m in members])
    if tab == "upstox":
        path = STORE / "market-replay.sqlite"
        output = []
        sessions = {}
        prefix = "https://api.upstox.com/v3/historical-candle/"
        pattern = prefix + "%"
        if instrument:
            pattern = prefix + quote(instrument, safe="") + "/days/1/%"
        with sqlite3.connect(path.as_uri()+"?mode=ro", uri=True) as db:
            for url,raw,digest,received in db.execute("SELECT url,body,digest,received FROM receipt WHERE url LIKE ? ORDER BY received DESC,url", (pattern,)):
                key = unquote(urlsplit(url).path.split("/")[3])
                if instrument and instrument != key:
                    continue
                if hashlib.sha256(raw).hexdigest() != digest:
                    raise ValueError("Upstox receipt checksum mismatch")
                ordered = sorted(json.loads(raw)["data"]["candles"],key=lambda c:c[0])
                if not ordered:
                    continue
                if instrument:
                    for candle in ordered:
                        day = candle[0][:10]
                        sessions.setdefault(day, (day,*candle[1:6]))
                else:
                    output.append((key,ordered[0][0][:10],ordered[-1][0][:10],len(ordered),ordered[-1][4],received))
        if instrument and sessions:
            return (f"{instrument} · {len(sessions)} saved daily sessions",
                    ("Session","Open","High","Low","Close","Volume"), [sessions[d] for d in sorted(sessions,reverse=True)])
        if not output:
            raise ValueError("No saved Upstox candles" + (f" for {instrument}" if instrument else ""))
        return ("Select an instrument to inspect its saved daily candles.", ("Instrument","From","Through","Bars","Last close","Received"), output)
    cached = ROOT / "gold-and-usdinr.json"
    if cached.is_file() and cached.stat().st_size:
        archive = json.loads(cached.read_text())
    else:
        path = STORE / "market-replay.sqlite"
        with sqlite3.connect(path.as_uri()+"?mode=ro", uri=True) as db:
            # Cached archives only. Page views never download or modify source data.
            def cached_rows(name):
                repo,rev,file,blob = market_replay.ARCHIVES[name]
                url = f"https://raw.githubusercontent.com/{repo}/{rev}/{quote(file)}"
                item = db.execute("SELECT url,body,digest,received FROM receipt WHERE url=?", (url,)).fetchone()
                if item is None:
                    raise ValueError("Archive has not been fetched")
                return item
            with sqlite3.connect(":memory:") as copy:
                copy.execute("CREATE TABLE receipt(url TEXT PRIMARY KEY, body BLOB,digest TEXT,received TEXT)")
                for name in market_replay.ARCHIVES:
                    copy.execute("INSERT INTO receipt VALUES(?,?,?,?)",cached_rows(name))
                archive = market_replay.archive_report(copy,None,5)
    if tab == "commodity":
        gold = archive["mcx_gold_dec_2025"]
        return (f"MCX GOLD · Dec 2025 expiry · {gold['first']} to {gold['last']} · {gold['observations']} sessions · historical price points",
                ("Decision","Session","Open","Close","Points"),
                [(r["signal_date"],r["session"],r["open"],r["close"],r["points"]) for r in reversed(gold["signals"])])
    fx = archive["nse_usdinr_aug_2026"]
    return ("NSE USDINR · Aug 2026 expiry · one long lot settlement change ₹"+fx["one_long_lot_change_inr"],
            ("Settlement date","INR per USD"),fx["marks"])


def page(report, tab, source, instrument=None):
    links = " ".join(f'<a href="/{p}" aria-current="{("page" if p == tab else "false")}">{label}</a>'
                     for p,label in MENU.items())
    if tab in ("holdout","development"):
        note = f"{source} · {report['sessions']} sessions · {report['trial_count']} trials · net of modelled costs"
        headers, records = HEADERS, rows(report,tab)
    else:
        try:
            note, headers, records = market_view(tab, instrument)
        except (ValueError, KeyError, IndexError, OSError, sqlite3.Error, TypeError) as exc:
            command = {"nifty200":"python3 results.py --sync-nifty",
                       "upstox":"python3 results.py --fetch 2025-01-01 2025-01-31 'NSE_EQ|INE009A01021'",
                       "commodity":"python3 results.py --sync-archive","currency":"python3 results.py --sync-archive"}[tab]
            note, headers, records = str(exc), ("Load data from the repository root",), [(command,)]
    head = "".join(f"<th>{escape(column)}</th>" for column in headers)
    rendered = []
    for row in records:
        cells = [escape(str(value)) for value in row]
        if tab == "upstox" and headers[0] == "Instrument":
            cells[0] = f'<a href="/upstox?instrument={quote(str(row[0]), safe="")}">{cells[0]}</a>'
        rendered.append("<tr>" + "".join(f"<td>{cell}</td>" for cell in cells) + "</tr>")
    body = "".join(rendered)
    return f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{MENU[tab]} · Quantdesk</title>
<style>{STYLE}nav{{flex-wrap:wrap}}</style><header>QUANTDESK<h1>Market research desk</h1></header>
<nav>{links}</nav><h2>{MENU[tab]}</h2><p>{escape(note)}</p><section><table><thead><tr>{head}</tr></thead>
<tbody>{body}</tbody></table></section></html>"""


def serve(report, port, source):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = urlsplit(self.path).path
            tab = path.removeprefix("/") or "holdout"
            if tab not in MENU:
                self.send_error(404)
                return
            instrument = parse_qs(urlsplit(self.path).query).get("instrument", [None])[0]
            data = page(report, tab, source, instrument).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        print(f"Open http://127.0.0.1:{server.server_port}  (Ctrl+C to stop)", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, default=None)
    parser.add_argument("--serve", action="store_true")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--sync-nifty", action="store_true")
    parser.add_argument("--sync-archive", action="store_true")
    parser.add_argument("--fetch", nargs="+", metavar="ARG", help="START END KEY [KEY ...] using Upstox")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--industry", help="Fetch this industry from your official Nifty 200 snapshot")
    group.add_argument("--nifty200", action="store_true", help="Fetch your official Nifty 200 basket")
    parser.add_argument("--save-token", action="store_true", help="Save or replace your private Upstox token")
    args = parser.parse_args()
    if (args.industry or args.nifty200) and not args.fetch:
        parser.error("Use --fetch START END with a basket selector")
    try:
        if args.save_token:
            if not sys.stdin.isatty():
                parser.error("--save-token requires an interactive terminal")
            credentials.save_token(getpass("Upstox access token (hidden): "))
            print("Upstox token saved for this user.")
            if os.environ.get("UPSTOX_ACCESS_TOKEN"):
                print("The current shell environment overrides the saved token. Use unset UPSTOX_ACCESS_TOKEN to use the saved value.")
            if not any((args.fetch,args.sync_nifty,args.sync_archive,args.serve)):
                sys.exit(0)
        STORE.mkdir(exist_ok=True)
        if args.sync_nifty:
            with universe.connect(STORE / "nifty200.sqlite") as db:
                print("Nifty 200:", universe.sync(db,"official"))
        if args.sync_archive or args.fetch:
            with sqlite3.connect(STORE / "market-replay.sqlite") as db:
                db.execute("CREATE TABLE IF NOT EXISTS receipt(url TEXT PRIMARY KEY, body BLOB,digest TEXT,received TEXT)")
                if args.sync_archive:
                    market_replay.archive_report(db,None,5)
                    print("Commodity and currency archive ready")
                if args.fetch:
                    if len(args.fetch)<2:
                        parser.error("--fetch requires START END KEY [KEY ...]")
                    args.keys = args.fetch[2:]
                    args.universe_db = STORE / "nifty200.sqlite"
                    keys = market_replay.selected_keys(args)
                    fetch_candles(db, keys, *args.fetch[:2])
        path = args.report or ROOT / "peer-pods.json"
        if not path.exists() and (args.report is None or path.name=="peer-pods.json"):
            if args.report:
                print(f"{path} missing; displaying bundled study.")
            path = ROOT / "data/peer-study-results.json"
        print(f"Historical study: {path.name}")
        report = json.loads(path.read_text())
        for phase in ("development", "holdout"):
            records = [HEADERS, *rows(report, phase)]
            widths = list(map(lambda column: max(map(len, column)), zip(*records)))
            print(f"\n{phase.upper()} · historical research")
            for record in records:
                print("  ".join(text.ljust(width) for text, width in zip(record, widths)))
        if args.serve:
            serve(report, args.port, path.name)
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as exc:
        parser.exit(1, f"Quantdesk: {exc}\n")
