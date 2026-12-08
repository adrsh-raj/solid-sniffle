"""Read a saved peer-pod study in the terminal or on localhost."""
import argparse
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from urllib.parse import urlsplit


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


def page(report, phase):
    links = " ".join(f'<a href="/{p}" aria-current="{("page" if p == phase else "false")}">{p.title()}</a>'
                     for p in ("development", "holdout"))
    head = "".join(f"<th>{column}</th>" for column in HEADERS)
    body = "".join("<tr>" + "".join(f"<td>{escape(cell)}</td>" for cell in row) + "</tr>"
                   for row in rows(report, phase))
    return f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Peer study · Quantdesk</title>
<style>{STYLE}</style><header>QUANTDESK<h1>Peer strategy results</h1>
<p>Historical research · {int(report['sessions'])} sessions · {int(report['trial_count'])} trials</p></header>
<nav>{links}</nav><h2>{phase.title()}</h2><section><table><thead><tr>{head}</tr></thead>
<tbody>{body}</tbody></table></section><footer>Net of modelled costs · DD = drawdown · — = unavailable</footer></html>"""


def serve(report, port):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = urlsplit(self.path).path
            if path not in ("/", "/development", "/holdout"):
                self.send_error(404)
                return
            data = page(report, "development" if path == "/development" else "holdout").encode()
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
    parser.add_argument("--report", type=Path, default=Path(__file__).resolve().parent / "data/peer-study-results.json")
    parser.add_argument("--serve", action="store_true")
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args()
    try:
        report = json.loads(args.report.read_text())
        for phase in ("development", "holdout"):
            records = [HEADERS, *rows(report, phase)]
            widths = list(map(lambda column: max(map(len, column)), zip(*records)))
            print(f"\n{phase.upper()} · historical research")
            for record in records:
                print("  ".join(text.ljust(width) for text, width in zip(record, widths)))
        if args.serve:
            serve(report, args.port)
    except (ValueError, KeyError, TypeError, OSError) as exc:
        parser.exit(1, f"Cannot display peer study: {exc}\n")
