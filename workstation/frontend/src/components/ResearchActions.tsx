import {Activity, Reading} from "./ResearchDisplay";
import {Overview} from "./OnlineEvidencePanel";
import React, { useState } from "react";
import { api } from "../api";

interface Filing {
  url: string;
  filing_date: string;
  category: string;
  subject: string;
}

function safeLink(url: string) {
  return /^https?:\/\//i.test(url);
}

export function Action({ label, pending, route, body }: {
  label: string; pending: string; route: string; body: Record<string, string>;
}) {
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<any>(null);
  const [error, setError] = useState("");
  async function run() {
    setBusy(true);
    setError("");
    setResult(null);
    try {
      setResult(await api(route, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)}));
    } catch (e) {
      setError(String(e));
    } finally {
      setBusy(false);
    }
  }
  return <div>
    <button type="button" disabled={busy} aria-busy={busy} onClick={run}>{busy ? pending : label}</button>
    {busy&&<Activity label={pending}/>}
    <div aria-live="polite">
      {error && <p>{error}</p>}
      {result?.summary && <Reading text={result.summary} title="Research summary"/>}
      {result?.coverage && <small>{result.coverage}</small>}
      <Overview report={result}/>
      {result?.sections?.map((s:any,i:number)=><article key={i}><a href={s.url} target="_blank" rel="noreferrer">Page {s.page} ↗</a> · {s.generated?"Qwen analysis":"Extracted text"}<Reading text={s.text} title={s.generated?"Qwen · Page notes":"Original text"}/></article>)}
      {!result?.notice && result?.message && <p>{result.message}</p>}
      {!result?.notice && result?.leads?.filter((l: {url:string}) => safeLink(l.url)).map((l: {url:string;title:string}) =>
        <div key={l.url}><a href={l.url} target="_blank" rel="noreferrer">{l.title}</a></div>)}
    </div>
  </div>;
}

export function PlotExplanation({id, target, brief = false}: {id:string; target:string; brief?:boolean}) {
  return <Action label={brief ? "Explain comparison with Qwen" : "Explain this plot with Qwen"} pending="Reading plotted evidence…" route="market/research/explain-plot" body={{result_id:id, target}}/>;
}

export function FilingFeed({rows, symbol}: {rows:Filing[]; symbol:string}) {
  const [count, setCount] = useState(6);
  function more() { setCount(n => Math.min(rows.length, n + 6)); }
  return <section>
    <h4>Exchange filings ({rows.length})</h4>
    <div className="filing-feed" role="region" tabIndex={0} aria-label="Exchange filings" onScroll={e => {
      const el = e.currentTarget;
      if (count < rows.length && el.scrollHeight - el.clientHeight - el.scrollTop < 60) more();
    }}>
      {rows.slice(0,count).map(row => <article key={row.url || row.filing_date + row.subject}>
        <small>{row.filing_date} · {row.category}</small>
        <p>{row.subject}</p>
        {safeLink(row.url) && <a href={row.url} target="_blank" rel="noreferrer">Open original filing ↗</a>}
        <div className="filing-actions">
          {safeLink(row.url) && <Action label="Summarize filing with Qwen" pending="Reading filing…" route="market/research/filing-action" body={{action:"summary",url:row.url}}/>}
          <Action label="Search with Tavily" pending="Searching Tavily…" route="market/research/filing-action" body={{action:"search",url:row.url,query:[symbol,row.filing_date,row.category,row.subject].join(" ").slice(0,400)}}/>
        </div>
      </article>)}
      {count < rows.length && <button type="button" onClick={more}>Load more filings</button>}
    </div>
  </section>;
}
