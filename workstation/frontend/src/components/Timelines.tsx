import React,{useEffect,useState} from "react";
import {api,downloadText} from "../api";

type Span=[string,string|null];
type Company={symbol:string;spells:Span[];original:Span[];comparison:Span[];status:string;first_price:string;last_price:string;sessions:number;expected:number;isin_matches:number;isin_conflicts:number;weights:number;adjusted:number;matched_notices:number;actions:number;filings:number;aliases:string[][]};
type Book={last_day:string;companies:Company[]};
const kinds=["Action","Membership","Prices","Raw","Snapshot","Scheme","Rename","Filings","Review","Circular","Vendor action","Secondary action","All"];
const labels=["NSE actions","Membership","Member prices","Early NSE prices","Roster & weights","Share exchanges","Ticker changes","Filings","Financial review","Reviewed circulars","Vendor actions","Other actions","Combined events"];
function spans(list:Span[]){
 return list.map(([a,b])=>(["2014-01-01","2015-01-01"].includes(a)?"Known from ":"From ")+a+(b?" · excluded from "+b:" · open")).join(" / ")||"No dated interval";
}
export function Timelines(){
 const [book,load]=useState<Book>(),[error,fail]=useState(""),[symbol,pick]=useState("ASIANPAINT");
 useEffect(()=>{api<Book>("constituents").then(load).catch(e=>fail(String(e)))},[]);
 if(error)return <p role="alert">{error} · Try <code>bash start-quantdesk.sh timelines --rebuild</code></p>;
 if(!book)return <article><p>Checking company records and circulars…</p><progress/></article>;
 const c=book.companies.find(x=>x.symbol===symbol)||book.companies[0];
 if(!c)return <p>No company records</p>;
 return <section className="qd-story">
  <div className="qd-head"><h3>Constituent timelines</h3><strong>Retrospective · {book.last_day}</strong></div>
  <p>Company records include former constituents. Dates from different reconstructions can disagree. Early snapshots establish individual observations only.</p>
  <div className="qd-controls"><label>Company<select value={c.symbol} onChange={e=>pick(e.target.value)}>
   {[...book.companies].sort((a,b)=>a.symbol.localeCompare(b.symbol)).map(x=><option key={x.symbol} value={x.symbol}>{x.symbol} · {x.spells.length?x.spells.some(([,b])=>!b)?"Open":"Former":"Snapshot"}</option>)}
  </select></label>
  <button onClick={()=>downloadText("constituent-audit.json",JSON.stringify(book,null,2),"application/json")}>Export all coverage</button></div>
  <h3>{c.symbol} · {c.status}</h3>
  <p>{spans(c.spells)}</p>
  <div className="qd-stats">
   <div>Member price rows<b>{c.sessions.toLocaleString()} / {c.expected.toLocaleString()}</b>{c.first_price||"—"} → {c.last_price||"—"}</div>
   <div>Upstox adjusted<b>{c.adjusted.toLocaleString()}</b>{c.sessions-c.adjusted} other price rows</div>
   <div>NSE actions<b>{c.actions}</b>Across company history</div>
   <div>Daily weights<b>{c.weights}</b>Member sessions with weights</div>
  </div>
  <details><summary>Check sources · {c.matched_notices} matched membership boundaries · {c.filings.toLocaleString()} filing records</summary>
   <p>Monthly ISIN cross-check · {c.isin_matches} matching sessions · {c.isin_conflicts} conflicts · {c.sessions-c.isin_matches-c.isin_conflicts} unconfirmed. The monthly archive is retrospective.</p>
   <p>Original reconstruction · {spans(c.original)}</p><p>Marketcalls since 2015 · {spans(c.comparison)}</p>
   {c.aliases.map(([day,a,b])=><p key={day}>{day} · {a} → {b}</p>)}
   <p>Agreement compares interval dates. The early archive boundary does not establish the first entry. Every price series retains its source. Raw and adjusted prices can differ.</p>
  </details>
  <Events key={c.symbol} company={c} last={book.last_day}/>
 </section>;
}
function Events({company:c,last}:{company:Company,last:string}){
 const [kind,view]=useState("Action"),[through,date]=useState(last),[only,filter]=useState(false),[page,move]=useState(0);
 const [result,show]=useState<{rows:any[];total:number}>(),[error,fail]=useState("");
 useEffect(()=>{
  let active=true;show(undefined);fail("");
  if(!through)return;
  const params=new URLSearchParams({through,view:kind,members_only:String(only),page:String(page)});
  api("constituents/"+encodeURIComponent(c.symbol)+"?"+params).then(x=>{if(active)show(x)}).catch(e=>{if(active)fail(String(e))});
  return ()=>{active=false};
 },[through,kind,c.symbol,only,page]);
 return <article>
  <div className="qd-controls">
   <label>Records<select value={kind} onChange={e=>{view(e.target.value);move(0);filter(false)}}>{kinds.map((k,i)=><option key={k} value={k}>{labels[i]}</option>)}</select></label>
   <label>Show through<input type="date" value={through} max={last} onChange={e=>{date(e.target.value);move(0)}}/></label>
   {!["Prices","Raw","Membership","Circular"].includes(kind)&&<label><input type="checkbox" checked={only} onChange={e=>{filter(e.target.checked);move(0)}}/> During membership only</label>}
  </div>
  <p>Dates filter the records below. The summary above covers the full archive. Unknown announcement times prevent trading use.</p>
  {kind==="Raw"&&<p>Historical NSE quotes across listings. A quote alone does not prove membership.</p>}
  {error?<p role="alert">{error}</p>:!through?<p>Select a date</p>:!result?<progress/>:<>
   <div className="qd-controls"><button disabled={!page} onClick={()=>move(page-1)}>Newer</button>
    <span>{result.total? (page*40+1)+"–"+Math.min(page*40+40,result.total)+" of "+result.total:"No matching records"}</span>
    <button disabled={(page+1)*40>=result.total} onClick={()=>move(page+1)}>Older</button></div>
   {result.rows.map((r,i)=><details className="qd-proof" key={[kind,through,page,i,only].join("-")}>
    <summary>{r.day} · {r.kind} · {r.closing!=null?"₹"+r.closing.toLocaleString("en-IN"):r.label||r.category||"Filing"} {r.factor!=null?" · price factor ×"+Number(r.factor.toPrecision(6)):""} · {r.in_index?"In Nifty 50":"Outside recorded intervals"}</summary>
    {r.source?.startsWith("https://")&&<a href={r.source} target="_blank" rel="noreferrer">Open source ↗</a>}
    <dl style={{display:"grid",gridTemplateColumns:"minmax(90px, 24%) 1fr",gap:6,overflowWrap:"anywhere"}}>
     {Object.entries(r).filter(([k,v])=>v!=null&&k!=="in_index").map(([k,v])=><React.Fragment key={k}><dt>{k.replaceAll("_"," ")}</dt><dd>{typeof v==="object"?JSON.stringify(v):String(v)}</dd></React.Fragment>)}
    </dl>
   </details>)}
  </>}
 </article>;
}
