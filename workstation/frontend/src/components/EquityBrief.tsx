import React, {useState} from "react";
import {api} from "../api";

function RefreshFinancials({symbol, isin}: {symbol:string; isin:string}) {
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState("");
  async function sync() {
    setBusy(true);
    try {
      const data = await api("upstox/fundamentals/sync", {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify({isin, symbol})});
      const income = data.sections?.income_statement;
      setStatus(income?.income_statement?.length ? "Saved. Press Ask again to compare refreshed results." :
        "Income statement unavailable. Check Upstox access" + (income?.error_status ? " (HTTP " + income.error_status + ")." : "."));
    } catch (e) { setStatus(String(e)); }
    finally { setBusy(false); }
  }
  return <div><button type="button" disabled={busy} aria-busy={busy} onClick={sync}>Refresh {symbol} fundamentals</button> <small role="status">{status}</small></div>;
}

export function EquityBrief({stats}: {stats:any}) {
  const symbols = Object.keys(stats.market_metrics || {});
  if (!symbols.length) return null;
  const facts = stats.financials;
  const rows: Array<[string, Array<unknown>]> = [];
  for (const metric of Object.keys(stats.market_metrics[symbols[0]])) {
    rows.push([metric, symbols.map(s => stats.market_metrics[s][metric])]);
  }
  const ratios = new Set<string>(symbols.flatMap(s => Object.keys(facts[s].ratios)));
  for (const ratio of ratios) rows.push([ratio, symbols.map(s => facts[s].ratios[ratio])]);
  const periods = Array.from(new Set<string>(symbols.flatMap(s => Object.keys(facts[s].quarterly_inr_crore))))
    .sort((a,b) => Date.parse("1 "+b)-Date.parse("1 "+a));
  return <>
    <table className="data-table"><thead><tr><th>Price, risk and valuation</th>{symbols.map(s => <th key={s}>{s}</th>)}</tr></thead>
      <tbody>{rows.map(([label, values]) => <tr key={label}><th>{label}</th>{values.map((v,i) => <td key={i}>{String(v ?? "—")}</td>)}</tr>)}</tbody></table>
    <h4>Consolidated quarterly results · ₹ crore</h4>
    {periods.length > 0 && <div style={{maxHeight:220,overflow:"auto"}}><table className="data-table"><thead><tr><th>Reporting quarter</th><th>Metric</th>{symbols.map(s => <th key={s}>{s}</th>)}</tr></thead>
      <tbody>{periods.flatMap(period => ["revenue","operating_profit","net_profit"].map(metric => <tr key={period+metric}><td>{period}</td><td>{metric.replace("_"," ")}</td>{symbols.map(s => <td key={s}>{facts[s].quarterly_inr_crore[period]?.[metric]?.toLocaleString("en-IN") ?? "—"}</td>)}</tr>))}</tbody></table></div>}
    {symbols.map(s => <div key={s}><small>{s} · {facts[s].source || "Upstox"} · {facts[s].retrieved_at || "No saved snapshot"} · {Object.keys(facts[s].quarterly_inr_crore).length} quarters</small>
      <RefreshFinancials symbol={s} isin={facts[s].isin}/></div>)}
  </>;
}
