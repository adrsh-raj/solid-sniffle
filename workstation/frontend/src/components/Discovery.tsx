import {Timelines} from "./Timelines";
import {DataCenter} from "./DataCenter";
import {Intelligence} from "./Intelligence";
import {Activity, Reading} from "./ResearchDisplay";
import React, {useEffect,useState} from "react";
import {api,fmtNum,downloadText} from "../api";
import {Dataset} from "./DataFeeds";
import {EChartBox} from "./EChartBox";

const post=(path:string,body={})=>api("discovery/"+path,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
const split=(s:string)=>s.split(",").map(s=>s.trim()).filter(Boolean);
function Grid({rows,columns,action}:{rows:any[],columns:string[],action?:(id:number)=>void}){
  if(!rows.length)return <p>No eligible observations yet.</p>;
  return <div className="qd-grid"><table><thead><tr>{columns.map(c=><th key={c}>{c.replaceAll("_"," ")}</th>)}{action&&<th>Paper</th>}</tr></thead>
    <tbody>{rows.map((row,i)=><tr key={i}>{columns.map(c=><td key={c}>{typeof row[c]==="number"?["probability","mean_probability","hit_rate"].includes(c)?fmtNum(100*row[c])+"%":fmtNum(row[c],4):row[c]??"—"}</td>)}
      {action&&<td><button disabled={!!row.tracked} onClick={()=>action(row.id)}>{row.tracked?"Tracked":"Paper ticket"}</button></td>}</tr>)}</tbody></table></div>
}
function Archive({archive,day,go}:{archive:any,day:string,go:(day:string)=>void}){
  const [query,search]=useState(""),[page,move]=useState(0);
  const rows=archive.quotes.filter((row:any)=>row.symbol.includes(query.trim().toUpperCase()));
  const pages=Math.ceil(rows.length/25), current=Math.max(0,Math.min(page,pages-1));
  const sample=rows[current*25];
  return <section className="qd-story" data-testid="legacy-archive">
    <div className="qd-head"><h3>{day} · {archive.quotes.length.toLocaleString("en-IN")} NSE equities</h3>
      <div className="qd-controls">{["previous","next"].map(k=><button key={k} disabled={!archive[k]} onClick={()=>{go(archive[k]);move(0)}}>{k==="previous"?"← Previous":"Next →"} {archive[k]}</button>)}</div></div>
    {!archive.quotes.length?<p>No archive file for this date. Choose a nearby available session.</p>:<>
      <p>These are all EQ listings in the exchange file. Index membership and weight require separate records. Prices are raw rupees before split or dividend adjustments.</p>
      <div className="qd-controls"><label>Find a symbol<input type="search" value={query} placeholder="RELIANCE, INFY…" onChange={e=>{search(e.target.value);move(0)}}/></label>
        <a href={archive.source}>NSE source ZIP ↗</a>
        <button onClick={()=>downloadText("NSE-EQ-"+day+".json",JSON.stringify(archive.quotes))}>Export full session</button></div>
      {sample?<><p><strong>{sample.symbol}</strong> opened at ₹{sample.opening.toFixed(2)} and closed at ₹{sample.closing.toFixed(2)}. Volume was {sample.volume.toLocaleString("en-IN")} shares.</p>
      <Grid rows={rows.slice(current*25,current*25+25)} columns={["symbol","opening","high","low","closing","volume","isin"]}/>
      <div className="qd-controls"><button disabled={!current} onClick={()=>move(current-1)}>Previous page</button>{rows.length} matches · Page {current+1} of {pages}<button disabled={current+1>=pages} onClick={()=>move(current+1)}>Next page</button></div></>:<p>No matching symbol on {day}.</p>}
    </>}
  </section>
}

export function Focus({active,archiveRequest=0}:{active:boolean,archiveRequest?:number}){
  const [asset,choose]=useState("nifty50"),[day,setDay]=useState(""),[q,search]=useState("");
  const [snapshot,report]=useState<any>(null),[err,fail]=useState(""),[loading,busy]=useState(false);
  const [revision,refresh]=useState(0);
  function showArchive(){choose("nifty50");setDay("2004-01-01");refresh(n=>n+1)}
  useEffect(()=>{if(archiveRequest){showArchive();document.querySelector(".qd-lab")?.scrollTo?.(0,0)}},[archiveRequest]);
  useEffect(()=>{
    if(!active)return;
    let stale=false;
    busy(true);fail("");report(null);
    api("focus?asset="+asset+(day?"&day="+encodeURIComponent(day):""))
      .then(x=>{if(!stale)report(x)}).catch(e=>{if(!stale)fail(String(e))})
      .finally(()=>{if(!stale)busy(false)});
    return ()=>{stale=true};
  },[active,asset,day,revision]);
  const r=snapshot?.asset===asset&&(!day||day===snapshot.date)?snapshot:null;
  if(!active)return null;
  return <article>
    <div className="qd-head"><h3>Nifty 50 &amp; Gold · Historical data</h3><strong>Research only</strong></div>
    <div className="qd-controls">
      <label>Universe<select value={asset} onChange={e=>choose(e.target.value)}><option value="nifty50">Nifty 50 + members</option><option value="gold">Gold</option></select></label>
      <label>Observation date<input type="date" value={day} onChange={e=>setDay(e.target.value)}/></label>
      <button onClick={showArchive}>Open 2004 archive</button>
      <button onClick={()=>{setDay("");refresh(n=>n+1)}}>Latest session</button>
      {r&&<button onClick={()=>downloadText(asset+"-"+r.date+".json",JSON.stringify(r,null,2))}>Export snapshot</button>}
    </div>
    {loading&&<Activity label="Checking dated records"/>}{err&&<p role="alert">{err}</p>}
    {r&&<>
      <h3>{r.date} · {asset==="gold"?"Gold quotes":"Nifty 50 · "+(r.index[0]?.px?.toFixed(2)??"No close")}</h3>
      {asset==="gold"?<>
        <p>Quotes are separate by product and unit. Monthly averages, vendor bars and futures are not interchangeable.</p>
        <Grid rows={r.prices} columns={["series","day","val","unit","origin"]}/>
      </>:<>
        {r.nse&&<>
          {r.nse.archive&&<Archive archive={r.nse.archive} day={r.date} go={setDay}/>}
          <details><summary>Research v2 · development trials · {r.nse.v2?.length||0} recent runs</summary>
            <p>Reconstructed membership · residual and overnight factors · assumed costs. Missing point-in-time records block promotion. Preview with <code>bash start-quantdesk.sh v2</code>.</p>
            {r.nse.v2?.map((t:any)=><details key={t.id}><summary>{t.id} · {t.state} · {t.cohorts} cohorts</summary><pre>{JSON.stringify(t.report,null,2)}</pre></details>)}
          </details>
          <h3>NSE Indices · price and total return</h3>
          {r.nse.benchmarks.length>0&&<p>PR tracks index prices. TRI includes reinvested dividends. Both are index levels, not percentage returns.</p>}
          <Grid rows={r.nse.benchmarks} columns={["series","day","level"]}/>
          <details><summary>Official archive coverage and corporate actions</summary>
            <Grid rows={r.nse.coverage} columns={["series","first_day","last_day","records"]}/>
            <p>Latest 40 ex-dates for the selected roster. Missing announcement times block predictive use. Raw archive closes can differ from adjusted vendor quotes.</p>
            <Grid rows={r.nse.actions||[]} columns={["symbol","isin","ex_date","subject","available_at"]}/>
            <h3>Estimated capital weights · same-day raw closes</h3>
            {Object.keys(r.nse.cap_estimates||{}).length ? <Grid rows={Object.entries(r.nse.cap_estimates).map(([symbol,weight_pct])=>({symbol,weight_pct}))} columns={["symbol","weight_pct"]}/> : <p>Blocked until all 50 dated memberships, raw closes, share counts and applicable float factors are present.</p>}
            {r.nse.released_factors?.length>0&&<><h3>Released crops and rainfall · latest 25</h3><Grid rows={r.nse.released_factors} columns={["symbol","field","period","available_at","value","unit","revision","source"]}/></>}
            <h3>Raw bhavcopy · roster or recent snapshot matches only</h3>
            <Grid rows={r.nse.raw_bars||[]} columns={["symbol","opening","closing","volume"]}/>
          </details>
        </>}
        <p>{r.history.first_day} to {r.history.last_day} · {r.history.sessions} roster sessions · {r.history.full_prices} with 50 closes · {r.history.weighted_sessions} with imported daily weights</p>
        <p role="status">{r.members.length===0?"No roster for this date. No substitution from current stocks.":r.members[0].kind==="RECONSTRUCTED"?"Reconstructed membership · symbol matches only. Daily weights unavailable. Verify aliases and corporate actions before testing.":"Imported day file · structural checks only."}</p>
        {r.special_lines.length>0&&<><h3>Temporary demerger lines · inspect separately</h3><Grid rows={r.special_lines} columns={["entity","from_day","listing","until_exclusive","state"]}/>{r.special_lines.map((line:any)=><a key={line.entity} href={line.notice} target="_blank" rel="noreferrer">Exchange notice · {line.entity}</a>)}</>}
        <h3>{r.members.length} members · {r.members.filter((m:any)=>m.closing!=null).length} closes</h3>
        <Grid rows={r.members} columns={["symbol","isin","weight_pct","opening","closing","volume","deliv_per","ex_events","origin"]}/>
        {r.ownership?.length>0&&<details className="qd-story"><summary>Ownership at 4 pm IST · {r.ownership.length} issuers</summary>
          <p>Each row shows the most recent reporting period available by the selected session. Public holding can include strategic holdings. Index float weights require separate evidence. A dash means the figure could not be confirmed.</p>
          <Grid rows={r.ownership} columns={["symbol","period","available_at","shares","promoter_pct","public_pct"]}/>
        </details>}
        <p>Financial disclosures received by cutoff · {r.financials.length} matched issuers. Available statements are included in the JSON export.</p>
        <h3>Latest reconstructed change by selected date</h3>
        <Grid rows={r.changes} columns={["announcement_date","effective_day","action","symbol","evidence"]}/>
        <details><summary>All recorded replacements through this date</summary><Grid rows={r.change_log} columns={["announcement_date","effective_day","action","symbol","evidence"]}/></details>
        {!!r.anchor_history?.snapshots&&<details open={!r.members.length}>
          <summary>Historical snapshots · {r.anchor_history.first_day} to {r.anchor_history.last_day} · {r.anchor_history.snapshots} rosters · {r.anchor_history.weighted} with percentages</summary>
          <p>Community archive · static sectors · some periods reconstructed. Anchor percentages apply to the snapshot date. Estimated percentages use price changes through {r.date} assuming constant shares and float. Blank weights are unknown.</p>
          {r.anchors.length?<Grid rows={r.anchors} columns={["anchor_day","symbol","sector","anchor_pct","estimated_pct"]}/>:<p>No snapshot within 40 days before or on this date.</p>}
        </details>}
        <details><summary>Monthly fund proxy · separate from daily index weights</summary>
          <p>Normalised holdings for reference. Assumed release dates are unverified.</p>
          <Grid rows={r.monthly_proxy} columns={["as_of_date","company_name","isin","industry","proxy_pct","assumed_release"]}/>
        </details>
        {r.audit.length>0&&r.date<"2014-01-01"&&<p>Excluded early archive · {r.audit[0].day} had {r.audit[0].names} candidate names. Unverified.</p>}
      </>}
      <h3>Linked observations</h3>
      <p>Latest observation on or before this date. Check age and receipt time. Trailing z compares with up to 10 prior readings in the same calendar month, minimum 5. Reference rows may include later revisions and cannot be used as historical trading inputs.</p>
      <label>Find series <input placeholder="ONI, IOD, crop, real, Brent, rain…" value={q} onChange={e=>search(e.target.value)}/></label>
      <Grid rows={r.factors.filter((v:any)=>v.series.toLowerCase().includes(q.toLowerCase()))} columns={["series","day","age_days","val","unit","trailing_z","crop_change_pct","status","origin"]}/>
      <details><summary>Available history and source files</summary>
        <Grid rows={r.coverage} columns={["series","first_day","last_day","records","unit","origin"]}/>
        {r.sources.map((s:any)=><a key={s.file} href={s.url} target="_blank" rel="noreferrer" style={{display:"inline-block",padding:7}}>{s.file}</a>)}
      </details>
    </>}
  </article>
}

function Portfolio({active}:{active:boolean}){
  const [items,setItems]=useState<any>({sources:[],runs:[]});
  const [source,choose]=useState(""),[selected,select]=useState("");
  const [result,setResult]=useState<any>(null);
  const [error,fail]=useState(""),[refresh,reload]=useState(0);
  useEffect(()=>{
    if(!active)return;
    let stopped=false,timer:number|undefined;
    async function load(){
      try{
        const list=await api("portfolio");
        if(stopped)return;
        setItems(list);
        const id=selected||list.runs[0]?.id;
        const row=id?await api("portfolio/"+id):null;
        if(stopped)return;
        setResult(row);fail("");
        if(row&&row.done<row.total)timer=window.setTimeout(load,5000);
      }catch(e){if(!stopped)fail(String(e))}
    }
    void load();
    return ()=>{stopped=true;window.clearTimeout(timer)};
  },[active,selected,refresh]);
  const id=source||items.sources[0]?.id;
  const r=result;
  return <div hidden={!active}>
    <article>
      <div className="qd-head"><h3>Capital account · development replay</h3><button onClick={()=>reload(x=>x+1)}>Refresh portfolios</button></div>
      <p>Assumed current fees · snapshot membership and adjusted prices can bias results. One account, no leverage. Cash earns zero.</p>
      {error&&<p role="alert">{error}</p>}
      {id?<><label>Source history <select value={id} onChange={e=>choose(e.target.value)}>{items.sources.map((s:any)=><option key={s.id} value={s.id}>{s.basket||"Equities"} · {s.sessions} sessions · {s.id}</option>)}</select></label>
      <p>Check inputs in the terminal. Replace --plan with --run to start a separate account.</p>
      <code style={{overflowWrap:"anywhere"}}>bash start-quantdesk.sh portfolio --source {id} --capital 1000000 --positions 10 --plan</code></>:<p>Requires a completed equity scan with assumed current costs.</p>}
    </article>
    {items.runs.length>0&&<article><label>Saved account <select value={selected||items.runs[0].id} onChange={e=>{select(e.target.value);setResult(null)}}>{items.runs.map((v:any)=><option key={v.id} value={v.id}>{v.id} · {v.done}/{v.total}</option>)}</select></label></article>}
    {r&&<article>
      <div className="qd-head"><h3>Account value · ₹{fmtNum(r.nav)}</h3><strong>Net {fmtNum(r.net_pct)}% · max drawdown {fmtNum(r.max_dd)}%</strong></div>
      <p>Source {r.source} · {r.lookback} sessions · hold {r.horizon} · {r.scheduled_macro?"reconstructed DXY enabled":"scheduled DXY off"} · initial ₹{fmtNum(r.capital)} · cash ₹{fmtNum(r.cash)} · costs ₹{fmtNum(r.costs)} · {r.closed} closed · {r.missed} missed</p>
      {r.done<r.total&&<><progress value={r.done} max={r.total}/> {r.done}/{r.total} saved · Auto-refresh every 5s<p>Resume if stopped</p><code>bash start-quantdesk.sh portfolio --resume {r.id} --run</code></>}
      {(r.stale_sessions>0||r.holdings.length>0||r.invalid_cohorts>0)&&<p role="alert">{r.stale_sessions} stale sessions · {r.holdings.length} open positions marked at last available price · {r.invalid_cohorts} unusable sample baskets</p>}
      {r.daily.length>0&&active&&<EChartBox height={320} option={{tooltip:{trigger:"axis",renderMode:"richText"},legend:{textStyle:{color:"#b7cad7"}},grid:{left:95,right:35},xAxis:{type:"category",data:r.daily.map((x:any)=>x.day)},yAxis:{type:"value"},dataZoom:[{type:"inside"},{type:"slider"}],series:["nav","cash"].map((key,i)=>({type:"line",name:i?"Cash ₹":"NAV ₹",showSymbol:false,color:i?"#d9af62":"#42ccb4",data:r.daily.map((x:any)=>Number(x[key].toFixed(2)))}))}}/>}
      <h3>Entry decisions</h3>
      <p>{Object.entries(r.decisions).map(([key,n])=>key+" · "+n).join("   /   ")}</p>
      <p>Edge is a conservative estimate of basket gross return. The hurdle uses the highest round-trip cost percentage among orders plus 5 bps. Edge and hurdle are in percent.</p>
      <Grid rows={r.daily.filter((x:any)=>x.reason).slice(-20).reverse().map((x:any)=>({...x,factors:x.factors.join(", ")}))} columns={["day","reason","regime","samples","edge_pct","hurdle_pct","factors"]}/>
      <h3>Latest closed positions · ₹</h3>
      <Grid rows={r.trades.slice(-30).reverse()} columns={["symbol","sector","signal","qty","entry_day","entry","exit_day","exit","buy_cost","sell_cost","net"]}/>
      <button onClick={()=>downloadText("portfolio-"+r.id+".json",JSON.stringify(r,null,2))}>Download full account history</button>
    </article>}
  </div>
}

export function Report({report}:{report:any}){
  const [r,replace]=useState(report);
  const [writing,write]=useState(""),[failure,failed]=useState("");
  async function interpret(topic:string){
    failed(""); write(topic);
    try{
      replace(await post("reports/"+r.report_id+"/interpret?topic="+encodeURIComponent(topic)));
      window.dispatchEvent(new Event("qd-report-saved"));
    }catch(e){failed(String(e))}finally{write("")}
  }
  const [point,setPoint]=useState<any>(null);
  const seq=React.useRef(0);
  const anchor=React.useRef<HTMLDivElement>(null);
  async function select(kind:string,name:string,index=0,other=""){
    const token=++seq.current;
    setPoint({busy:true});
    anchor.current?.scrollIntoView({block:"nearest"});
    try{
      const out=await post("explain",{kind,name,other,index,report_id:r.report_id});
      if(token===seq.current)setPoint(out);
    }catch(e){if(token===seq.current)setPoint({text:String(e)})}
  }
  const {results,chart,notes}=r;
  const names=Object.keys(chart);
  const rel=results.regression.filter((v:any)=>v.r!=null);
  const matrix=rel.flatMap((v:any)=>[[names.indexOf(v.x),names.indexOf(v.y),v.r],[names.indexOf(v.y),names.indexOf(v.x),v.r]]);
  const axis={type:"category",data:names,axisLabel:{rotate:30}};
  return <>
    <div className="qd-head"><h3>{notes.comparison?"Qwen research brief":notes.status?.startsWith("Python only")?"Python report":"Python results · Qwen brief unavailable"}</h3><button onClick={()=>downloadText("research.json",JSON.stringify(r,null,2))}>Download report</button></div>
    {notes.status&&<p role="status">{notes.status}</p>}
    {rel.length>0&&<section className="qd-story"><h3>How the series moved together</h3>
      {rel.slice(0,3).map((v:any,i:number)=><p key={i}><strong>{v.x} and {v.y}</strong> · Correlation {fmtNum(v.r,3)}. {Math.abs(v.r)<0.2?"The linear pattern was weak.":v.r>0?"They tended to move together.":"They tended to move in opposite directions."}</p>)}
      <small>Values near zero indicate little linear association. Even a strong relationship cannot establish a cause.</small></section>}
    <Reading title="Qwen · What the evidence shows" text={notes.comparison}/>
    {Object.entries(notes.sections||{}).map(([key,body])=><Reading key={key} title={"Qwen · "+key} text={String(body)}/>)}
    <div className="qd-controls">
      <button disabled={!!writing} onClick={()=>interpret("overview")}>{notes.comparison?"Rewrite brief with Qwen":"Generate Qwen brief from saved data"}</button>
      {["financials","risk","regression","trend","seasonality","regimes","sectors"].filter(k=>Object.keys(results[k]||{}).length).map(k=><button key={k} disabled={!!writing} onClick={()=>interpret(k)}>Explain {k}</button>)}
    </div>
    {writing&&<Activity label={"Qwen · reading saved evidence for "+writing}/>}
    {failure&&<p role="alert">{failure}</p>}
    <h3>Python evidence</h3>
    <p>Descriptive analysis of available observations. Daily changes in %, net flows in ₹ crore. Dates match by session label. Reporting delays and revisions may affect comparisons.</p>
    {r.trace.map((t:any,i:number)=><p key={i}>{i+1} · {t.tool} — {t.purpose}</p>)}
    {r.warnings?.map((w:string)=><p role="alert" key={w}>{w}</p>)}
    {Object.keys(r.coverage).filter(name=>!r.coverage[name].n&&!r.warnings?.some((w:string)=>w.startsWith(name+" · no daily"))).map(name=><p role="alert" key={name}>{name} · No daily changes. Check price history in F9.</p>)}

    <div ref={anchor} aria-live="polite"><small>Click a return, year, heatmap cell or graph edge for its explanation.</small>
    {point&&<article><button onClick={()=>{++seq.current;setPoint(null)}}>Close</button>{point.busy?<Activity label="Reading selected evidence"/>:<Reading title="Selected evidence" text={point.text}/> }
      {point.evidence&&<pre>{JSON.stringify(point.evidence,null,2)}</pre>}</article>}</div>
    <Grid rows={Object.entries(r.coverage).map(([symbol,c]:any)=>({symbol,...c,sources:c.sources?.join(", ")}))} columns={["symbol","n","first","last","sources","basis","sector","industry"]}/>
    {names.length>0 && <EChartBox onClickPoint={(i,p)=>select("observation",p.seriesName,i)} height={330} option={{tooltip:{trigger:"axis",renderMode:"richText"},legend:{textStyle:{color:"#abbecd"}},dataZoom:[{type:"slider"},{type:"inside"}],xAxis:{type:"time"},yAxis:[{type:"value",name:"%"},{type:"value",name:"₹ cr"}],series:names.map(name=>({name,type:"line",showSymbol:true,symbolSize:4,data:chart[name],yAxisIndex:r.flows.includes(name)?1:0}))}}/>}
    {Object.entries(results.financials).map(([name,f]:any)=><article key={name}><h3>{name} · Consolidated financials</h3>
      <small>₹ crore · EPS in ₹ · Growth and margin in % · {f.source || "No fundamentals synced"} {f.retrieved_at}</small>
      {f.fiscal.some((v:any)=>v.revenue!=null||v.profit!=null)&&<EChartBox onClickPoint={i=>select("annual",name,i)} height={250} option={{tooltip:{trigger:"axis",renderMode:"richText"},legend:{textStyle:{color:"#b7cad7"}},xAxis:{type:"category",data:f.fiscal.map((v:any)=>v.FY)},yAxis:{type:"value",name:"₹ cr"},series:["revenue","profit"].map(k=>({name:k,type:"bar",data:f.fiscal.map((v:any)=>v[k])}))}}/>}
      <Grid rows={f.fiscal} columns={["FY","quarters","revenue","revenue_growth_pct","profit","profit_growth_pct","eps","diluted_eps","margin_pct","basis","revenue_quarter_sum","profit_quarter_sum"]}/>
      <small>Basis lists revenue then profit. Reported annual values take priority. A differing quarterly sum appears alongside.</small>
      <details><summary>Quarterly disclosures and ratios</summary><pre>{JSON.stringify([f.quarterly_inr_crore,f.ratios],null,2)}</pre></details>
      <Reading text={notes["financials / "+name]}/><details open><summary>Year-by-year review</summary>{r.annual_review?.[name]?.map((line:string)=><p key={line}>{line}</p>)}</details></article>)}
    <h3>Risk & relationships</h3>
    <Grid rows={Object.entries(results.risk).map(([symbol,v]:any)=>({symbol,...v}))} columns={["symbol","observations","annualized_vol_pct_252","drawdown_pct","historical_VaR95_loss_pct"]}/>
    <Reading text={notes["risk / risk"]}/>
    {rel.length>0&&<div className="qd-charts"><EChartBox onClickPoint={(_,p)=>select("relationship",names[p.value[0]],0,names[p.value[1]])} option={{grid:{left:120,bottom:85},xAxis:axis,yAxis:axis,tooltip:{renderMode:"richText"},visualMap:{min:-1,max:1,show:false,inRange:{color:["#d8855d","#243448","#24b6ab"]}},series:[{type:"heatmap",data:matrix,label:{show:true,formatter:(p:any)=>fmtNum(p.value[2])}}]}}/>
      <EChartBox onClickPoint={(_,p)=>p.dataType==="edge"?select("relationship",p.data.source,0,p.data.target):select("instrument",p.name)} option={{tooltip:{renderMode:"richText"},series:[{type:"graph",layout:"circular",roam:true,symbolSize:18,label:{show:true,color:"#dfebf6",position:"bottom"},data:names.map(name=>({name})),links:rel.map((v:any)=>({source:v.x,target:v.y,value:v.r,lineStyle:{color:v.r<0?"#e78561":"#46dccc",width:1+5*Math.abs(v.r)}}))}]}}/></div>}
    <Grid rows={results.regression} columns={["x","y","n","first","last","r","slope","intercept","p_value","beta_y_vs_x"]}/>
    <p>Pairwise OLS, unadjusted p-values. Missing common observations excluded. Sector groups cover selected companies only.</p><Reading text={notes["regression / regression"]}/>
    {["trend","seasonality","regimes","sectors"].map(k=>{
      const rows=Object.entries(results[k]).flatMap(([name,v]:any)=>k==="seasonality"
        ?Object.entries(v).map(([month,m]:any)=>({name,month,...m}))
        :[{name,...v,...(v.members?{members:v.members.join(", ")}:{})}]);
      return <article key={k}><h3>{k}</h3><Reading text={notes[k+" / "+k]}/>
        <Grid rows={rows} columns={Object.keys(rows[0]||{})}/></article>
    })}
  </>
}

const StableReport=React.memo(Report);
const cols=["day","engine","rank","symbol","sector","regime","score","expected","probability","samples","entry_day","entry","exit_day","exit","buy_cost","sell_cost","actual","error"];
export function Discovery({datasets,selected,archiveRequest=0}:{datasets:Dataset[],selected:string,archiveRequest?:number}){
  const real=datasets.filter(d=>!d.synthetic && d.frequency==="1d");
  const [dataset,setDataset]=useState(real.find(d=>d.id===selected)?.id||real[0]?.id||"");
  useEffect(()=>{
    if(!dataset&&real.length)setDataset(real.find(d=>d.id===selected)?.id||real[0].id);
  },[datasets,selected]);
  const [windows,setWindows]=useState<any[]>([]);
  const [forward,setForward]=useState(""),[calendar,setCalendar]=useState("NSE_EQUITY_2026_V1"),[working,setWorking]=useState(false);
  const [ticket,setTicket]=useState<any>();
  const [combinations,setCombinations]=useState("single"),[lookback,setLookback]=useState(20);
  const [feature,setFeature]=useState("");
  const [mode,setMode]=useState("signals_only");
  const [universe,setUniverse]=useState("Snapshot"),[engine,setEngine]=useState("All"),[start,setStart]=useState("");
  const [horizon,setHorizon]=useState(5),[quantity,setQuantity]=useState(1),[slip,setSlip]=useState(5);
  const [index,setIndex]=useState<any>(),[id,setId]=useState(""),[run,setRun]=useState<any>(),[offset,setOffset]=useState(0);
  const [question,setQuestion]=useState(""),[symbols,setSymbols]=useState(""),[catalog,setCatalog]=useState("");
  const [tab,setTab]=useState(archiveRequest?"Nifty 50 & Gold":"Opportunity scanner");
  useEffect(()=>{if(archiveRequest)setTab("Nifty 50 & Gold")},[archiveRequest]);
  const [sync,setSync]=useState(false);
  const [job,setJob]=useState(""),[researchError,setResearchError]=useState("");
  const [saved,setSaved]=useState<any[]>([]),[range,setRange]=useState<any>();
  const [quick,setQuick]=useState(false);
  const loadSaved=()=>api("discovery/reports").then(setSaved).catch(e=>setResearchError(String(e)));
  useEffect(()=>{
    const reload=()=>{void loadSaved()};
    if(tab==="Python research")reload();
    window.addEventListener("qd-report-saved",reload);
    return ()=>window.removeEventListener("qd-report-saved",reload)
  },[tab]);
  const [basket,setBasket]=useState<any>(),[choice,choose]=useState("");
  useEffect(()=>{
    setBasket(null);choose("");setRange(null);
    if(!dataset)return;
    let live=true;
    api("discovery/baskets/"+encodeURIComponent(dataset)).then(b=>{
      if(!live)return;
      setBasket(b);
      if(!b.equity){
        choose(b.choices.find((c:any)=>c.dataset)?.name||b.choices[0]?.name||"");
        setMode("signals_only");setUniverse("Snapshot");
      }
    }).catch(e=>{if(live)setBasket({error:String(e)})});
    return ()=>{live=false}
  },[dataset]);
  const subset=basket?.choices?.find((c:any)=>c.name===choice);
  const source=basket?.equity?dataset:subset?.dataset;
  useEffect(()=>{
    setRange(null);
    if(!source)return;
    let live=true;
    const timer=setTimeout(()=>api("discovery/window/"+encodeURIComponent(source)+"?lookback="+lookback)
      .then(r=>{if(live)setRange(r)}).catch(e=>{if(live)setRange({error:String(e)})}),300);
    return ()=>{live=false;clearTimeout(timer)}
  },[source,lookback]);
  const tooLate=range?.last && start>range.last;
  const [report,setReport]=useState<any>(),[busy,setBusy]=useState(false),[error,setError]=useState("");
  useEffect(()=>{setWindows([])},[dataset,start]);
  const fail=(e:unknown)=>setError(String(e));
  function refresh(){return api("discovery/runs").then(x=>{setIndex(x);return x})}
  useEffect(()=>{refresh().then(x=>setId(x.runs[0]?.id||"")).catch(fail)},[]);
  useEffect(()=>{if(!id)return;let live=true;let timer:number;
    const poll=():void=>{void api("discovery/runs/"+id+"?offset="+offset).then(r=>{if(live){setRun(r);if(r.state==="running") timer=window.setTimeout(poll,1500)}}).catch(e=>{if(live){fail(e);timer=window.setTimeout(poll,3000)}})};
    poll();return ()=>{live=false;clearTimeout(timer)}
  },[id,offset,run?.state]);
  async function control(path:string,body={}){
    if(working)return;setWorking(true);
    setError("");
    try{const result=await post("runs"+path,body);const key=result.id||id;await refresh();setOffset(0);setId(key);setRun(await api("discovery/runs/"+key))}catch(e){fail(e)}finally{setWorking(false)}
  }
  async function analyse(){
    const progress_id=Array.from(crypto.getRandomValues(new Uint8Array(16)),b=>b.toString(16).padStart(2,"0")).join("");
    setJob(progress_id);setResearchError("");setBusy(true);
    try{
      setReport(await post("research",{question,symbols:split(symbols),catalog:split(catalog),sync,progress_id,quick}));
      void loadSaved();
    }catch(e){setResearchError(String(e))}finally{setBusy(false);setJob("")}
  }
  return <section className="qd-lab">
    <div className="qd-head"><div><small>QUANTDESK / F10</small><h2>Discovery</h2></div><strong>Paper only</strong></div>
    <div className="qd-controls">{["Nifty 50 & Gold","Intelligence","Timelines","Data center","Opportunity scanner","Portfolio","Python research"].map(t=><button key={t} aria-pressed={t===tab} onClick={()=>setTab(t)}>{t}</button>)}</div>
    <div hidden={tab!=="Python research"}>
      {saved.length>0&&<label>Reopen saved report <select disabled={busy} value={report?.report_id||""} onChange={async e=>{
        if(!e.target.value)return;
        setResearchError("");setBusy(true);
        try{setReport(await api("discovery/reports/"+e.target.value))}catch(e){setResearchError(String(e))}finally{setBusy(false)}
      }}><option value="">Choose report</option>{saved.map(r=><option key={r.id} value={r.id}>{new Date(r.saved*1000).toLocaleString()} · {r.id.slice(0,8)}</option>)}</select></label>}
      <article><div className="qd-controls"><label>NSE symbols<input value={symbols} placeholder="MARKSANS, CIPLA" onChange={e=>setSymbols(e.target.value)}/></label>
        <label>Catalogue series IDs<input value={catalog} placeholder="GOLD_COMEX_USD, USDINR_FRED_H10" onChange={e=>setCatalog(e.target.value)}/></label></div>
        <label><input type="checkbox" checked={sync} onChange={e=>setSync(e.target.checked)}/> Refresh selected company fundamentals from Upstox before analysis</label>
        <p>Leave selections empty for Qwen to identify companies and series, or enter comma-separated IDs, e.g. NIFTY50_TRI, BRENT_SPOT, RATIO_GOLD_BRENT, VIX, GOLD_COMEX_USD, USDINR_FRED_H10, FII_CASH_DAILY_NSE, DII_CASH_DAILY_NSE or NIFTY50_INDEX.</p>
        <label><input type="checkbox" checked={quick} onChange={e=>setQuick(e.target.checked)}/> Python only · skip Qwen for a faster report (enter symbols or series)</label>
        <textarea value={question} onChange={e=>setQuestion(e.target.value)} placeholder="Compare growth, drawdowns and relationship with currency changes…"/>
        <button disabled={busy||!question.trim()} onClick={analyse}>{busy?"Reading evidence and running tools…":"Run Python research"}</button></article>
      {busy&&<Activity job={job} label={job?"Starting research":"Opening saved report"}/>}
      {researchError&&<p role="alert">{researchError}</p>}
      {report&&<><h3>{report.question}</h3><StableReport key={report.report_id} report={report}/></>}
    </div>
    {tab==="Intelligence"&&<Intelligence/>}
    {tab==="Data center"&&<DataCenter/>}
    {tab==="Timelines"&&<Timelines/>}
    <Focus archiveRequest={archiveRequest} active={tab==="Nifty 50 & Gold"}/>
    <Portfolio active={tab==="Portfolio"}/>
    <div hidden={tab!=="Opportunity scanner"}>
    <p>Scanner results are independent signals. Open Portfolio to replay a shared cash balance.</p>
    {error&&<p role="alert">{error}</p>}
    <article><div className="qd-controls">
      <label>Historical snapshot<select value={dataset} onChange={e=>{setBasket(null);setRange(null);setFeature("");setDataset(e.target.value)}}><option value="">Choose daily bars</option>{real.map(d=><option key={d.id} value={d.id}>{d.name}</option>)}</select></label>
      {subset&&<label>Constituent equities<select value={choice} onChange={e=>choose(e.target.value)}>{basket.choices.map((c:any)=><option key={c.name} value={c.name}>{c.name} {c.error?"· incomplete":"· stocks"}</option>)}</select></label>}
      <label>Trial type<select value={mode} onChange={e=>setMode(e.target.value)}><option value="assumed_current">Assume current Upstox costs</option><option disabled={!!subset} value="verified">Verified net replay</option><option value="signals_only">Ranks only · no fills</option></select></label>
      <label>Universe<select disabled={!!subset} value={universe} onChange={e=>setUniverse(e.target.value)}><option value="NIFTY200">Nifty 200 · dated</option><option>Snapshot</option></select></label>
      <label>Engine<select value={engine} onChange={e=>setEngine(e.target.value)}><option value="All">Multi-strategy</option>{index?.engines.map((v:string)=><option key={v}>{v}</option>)}</select></label>
      <label>Combinations<select disabled={engine!=="All"} value={engine==="All"?combinations:"single"} onChange={e=>setCombinations(e.target.value)}>
      <option value="single">Base engines</option><option value="equal">All equal-weight subsets</option><option value="weighted">Subsets + ordered 2:1 pairs</option></select></label>
      <label>Lookback sessions<input type="number" min="6" max="252" value={lookback} onChange={e=>setLookback(+e.target.value)}/></label>
      <label>First decision<input type="date" max={range?.last} value={start} onChange={e=>setStart(e.target.value)}/></label>
      <label>Hold sessions<input type="number" min="1" max="60" value={horizon} onChange={e=>setHorizon(+e.target.value)}/></label>
      <label>Shares<input type="number" min="1" value={quantity} onChange={e=>setQuantity(+e.target.value)}/></label>
      <label>Slippage bps / side<input type="number" min="0" max="100" value={slip} onChange={e=>setSlip(+e.target.value)}/></label>
    </div>
    <p><strong>First decision</strong> · Earliest session to rank after {lookback} prior sessions. Leave blank for the earliest eligible date. A verified paper entry uses the next session’s open.</p>
    {dataset&&(!basket||source&&!range)&&<Activity label="Checking constituent coverage and decision dates"/>}
    {(basket?.error||subset?.error)&&<p role="alert">{basket?.error||subset.error}</p>}
    {subset?.dataset&&<p><strong>{choice} · {subset.count} current constituents</strong> matched by NSE equity ID in {subset.label}. Prices and holdout use this equity dataset. Membership recorded {subset.at}. Actual eligible count depends on lookback. Historical results have survivorship bias.</p>}
    {range?.first&&<p>Available decisions · {range.first} → {range.last} · Holdout starts {range.cutoff} <button onClick={()=>setStart(range.last)}>Last development session only</button></p>}
    {tooLate&&<p role="alert">Date is beyond development data. <button onClick={()=>setStart("")}>Clear first decision</button></p>}
    {range?.error&&<p role="alert">{range.error}</p>}
    {universe==="Snapshot"&&<p>Snapshot uses the selected basket, not verified historical membership. Only stocks with continuous tradable lookback data qualify.</p>}
    <details><summary>Dated sector and factor inputs</summary><p>Attach an immutable CSV to this snapshot. Required headers are symbol, available_at, source, sector, fundamental, macro. Use actual release times and independently checked values. Blank factors remain unavailable.</p>
      <input type="file" accept=".csv" disabled={!source} onChange={async e=>{const file=e.target.files?.[0];if(!file)return;const form=new FormData();form.append("file",file);try{const res=await api("discovery/features/"+encodeURIComponent(source),{method:"POST",body:form});setFeature(res.rows+" releases · "+res.revision);setError("")}catch(e){fail(e)}}}/><p>{feature}</p></details>
    {mode==="signals_only"?<p>Signals only. No trading costs, P&amp;L, ML training, forecasts or fills.</p>:mode==="assumed_current"?<p role="alert">Exploratory delivery simulation · ₹20 per order + ₹20 per sell debit and applicable model charges held constant across all dates. Minimum two sessions. Adjusted prices and current membership can bias results. Multi-strategy can train on matured outcomes.</p>:<p>Requires raw cash prices, dated costs and no unresolved actions. Multi-strategy enables local ML fitting once 30 matured labels exist.</p>}
    <p>Locked holdout excluded. Each pick is an independent paper trial. Snapshot mode may contain survivorship bias. No broker orders.</p>
    <details><summary>Verified delivery costs · Upstox standard</summary>
    <button onClick={()=>api("discovery/cost-coverage?first="+(start||"2016-01-01")+"&last="+(real.find(d=>d.id===dataset)?.last?.slice(0,10)||new Date().toISOString().slice(0,10))).then(setWindows).catch(fail)}>Check date coverage without running</button>
    {windows.length>0&&<Grid rows={windows} columns={["first","last","status","exchange_bps","evidence"]}/>}{index?.fees.map((f:any)=><p key={f.version}>{f.effective_from} → {f.effective_to} · {f.basis}</p>)}{index?.sources.map((s:string)=><p key={s}><a href={s} target="_blank" rel="noreferrer">{s}</a></p>)}</details>
    {engine==="All"&&combinations!=="single"&&<p role="status">This starts a local sweep of {combinations==="equal"?255:311} variants per session. Unavailable inputs are skipped. Comparing many trials increases selection bias.</p>}
    <button className="btn-primary" disabled={!source||!!tooLate||!range?.first||!index||working||run?.state==="running"} onClick={()=>control("",{dataset:source,constituents:subset?.name,roster_at:subset?.at,mode,universe,lookback,combinations:engine==="All"?combinations:"single",engines:engine==="All"?index.engines:[engine],start:start||null,horizon,quantity,slip_bps:slip})}>Scan &amp; rank opportunities</button></article>
    {working&&<Activity label="Updating trial"/>}
    {run?.state==="running"&&<Activity key={id} label={run.total?"Ranking sessions":"Validating history and coverage"} done={run.done} total={run.total}/>}
    <div className="qd-head"><h3>Trial history</h3><select value={id} onChange={e=>{setRun(null);setOffset(0);setId(e.target.value)}}>{index?.runs.map((r:any)=><option key={r.id} value={r.id}>{r.created} UTC · {r.id.slice(0,8)}</option>)}</select></div>
    {run&&run.id===id?<><div className="qd-controls"><strong>{run.state} · {run.done} / {run.total} sessions</strong>
      {run.total>0&&run.state!=="running"&&<progress max={run.total} value={run.done}/>}
      {run.state!=="complete"&&run.state!=="blocked"&&run.state!=="observing"&&<button disabled={working} onClick={()=>control("/"+id+(run.state==="running"?"/pause":"/resume"))}>{run.state==="running"?"Pause":"Resume"}</button>}
      <button onClick={()=>downloadText("trial-page.json",JSON.stringify(run,null,2))}>Export this page</button></div>
      {run.config.mode==="assumed_current"&&<p role="alert">Assumed current Upstox fees · exploratory net returns only · {run.excluded_fills||0} unfilled or unresolved signals excluded from outcomes. Check missing fills before comparing results.</p>}
      {run.config.constituents&&<p><strong>{run.config.constituents} · current equity basket</strong> · survivorship risk · membership {run.config.roster_at}</p>}
      <p role={run.state==="blocked"?"alert":"status"}>{run.message} {run.state==="blocked"&&"This saved trial stopped. Adjust settings above and start a new scan."}</p><details><summary>Configuration &amp; data revision</summary><pre>{JSON.stringify(run.config,null,2)}{"\n"}{run.revision}</pre></details>
      {run.state==="complete"&&run.config.mode!=="assumed_current"&&!run.config.constituents&&<article><h3>Forward paper desk</h3>
        <p>Use a fresh, separate raw NSE daily snapshot after the original holdout. Upload timestamp, symbol, open, high, low, close, volume, available_at and source. Use a complete lookback window. This view never trains a model or sends broker orders. The active trial supplies settings.</p>
        <div className="qd-controls">
        <label>Dedicated forward CSV<input type="file" accept=".csv" onChange={async e=>{const file=e.target.files?.[0];if(!file)return;const form=new FormData();form.append("file",file);try{const out=await api("discovery/forward-data",{method:"POST",body:form});setForward(out.id);setError("")}catch(e){fail(e)}}}/></label>
        <label>Snapshot ID<input value={forward} onChange={e=>setForward(e.target.value)}/></label>
        <label>Calendar<input value={calendar} onChange={e=>setCalendar(e.target.value)}/></label>
        <button disabled={!forward||working} onClick={()=>control("/"+id+"/forward",{dataset:forward,calendar})}>Rank latest session</button>
        <button disabled={!forward||working} onClick={()=>control("/"+id+"/reconcile",{dataset:forward,calendar})}>Reconcile observed bars</button>
        </div>
        <p>Probability uses the trial’s prior same-engine, rank and regime sample. Missing evidence leaves the forecast blank. To simulate an entry, queue before the next session. Upload later observed bars for reconciliation.</p>
        <Grid rows={run.forward||[]} columns={["day","symbol","sector","engine","votes","regime","probability","expected","samples","entry_day","exit_day","state","pnl_inr","actual","error"]}/>
        {(run.forward||[]).map((v:any)=><details key={v.id}><summary>{v.day} · {v.symbol} · {v.engine} · {v.state}</summary>
        {!v.submitted&&<button disabled={working} onClick={()=>control("/"+id+"/orders/"+v.id)}>Queue paper buy · {run.config.quantity} shares at next open</button>}
        <pre>{JSON.stringify(v,null,2)}</pre></details>)}</article>}
      <h3>Latest development session · {run.opportunities?.[0]?.day||(run.state==="running"?"waiting":"no picks")} · {run.variants} variants</h3>
      {run.opportunities?.length>0&&<section className="qd-story"><h3>How to read these picks</h3><p>On {run.opportunities[0].day}, <strong>{run.opportunities[0].engine}</strong> ranked <strong>{run.opportunities[0].symbol}</strong> #{run.opportunities[0].rank} within that strategy. {run.config.mode==="signals_only"?"This scan ranked candidates without simulating a buy or sale. There is no realised profit to report.":run.opportunities[0].probability==null?"There is no probability estimate for this pick. A blank field does not mean a 0% chance.":"Probability measures how often similar earlier trades made money. Expected return measures the average size of gains and losses."}</p></section>}
      <p>Historical picks only. Highest prior profit frequency per symbol, then expected return and rank. Votes count overlapping strategies, not independent confirmations. Dashes indicate insufficient data.</p>
      <Grid rows={run.opportunities||[]} columns={["symbol","sector","engine","regime","rank","probability","expected","samples","votes"]}/>
      <h3>Ranked signals · {run.config.mode==="verified"?"Verified net replay":run.config.mode==="assumed_current"?"Assumed current fees":"Ranks only · no fills"}</h3><p>Expected and actual net returns in %. Error = actual − expected in pp. Probability uses prior positive net outcomes. Forecasts require 30 matured, non-overlapping samples. Prices and costs in ₹.</p>
      <Grid rows={run.signals} columns={cols} action={run.config.mode==="verified"?key=>setTicket(run.signals.find((v:any)=>v.id===key)):undefined}/>
      <button disabled={!offset} onClick={()=>setOffset(offset-100)}>Newer</button><button disabled={run.signals.length<100} onClick={()=>setOffset(offset+100)}>Older</button>
      {ticket?.run===id&&<article><h3>Paper replay · {ticket.symbol} · {ticket.day}</h3>
        <p>{ticket.engine} · {run.config.quantity} shares · next open → session {run.config.horizon} close. The ticket tracks the recorded historical fill, including known outcomes. No live order.</p>
        <button onClick={()=>{control("/"+id+"/paper/"+ticket.id);setTicket(null)}}>Add paper trade</button> <button onClick={()=>setTicket(null)}>Cancel</button></article>}
      <h3>Paper replay blotter</h3><Grid rows={run.paper} columns={["state","invested","pnl_inr","cost_inr",...cols]}/>
      {run.paper.map((v:any)=><details key={v.id}><summary>{v.symbol} · {v.day} · {v.engine} · cost breakdown</summary><pre>{JSON.stringify([JSON.parse(v.buy_detail),JSON.parse(v.sell_detail)],null,2)}</pre>
      <button onClick={async()=>{try{await api("discovery/runs/"+id+"/paper/"+v.id,{method:"DELETE"});setRun(await api("discovery/runs/"+id+"?offset="+offset))}catch(e){fail(e)}}}>Remove from blotter</button></details>)}
      <h3>Forecast accuracy · prior forecasts only</h3>
      <p>Lower Brier score indicates smaller probability errors. MAE is the average absolute return error in percentage points. Decile 0 covers probabilities below 10%, decile 9 includes 100%.</p>
      <Grid rows={run.calibration||[]} columns={["engine","forecasts","mean_probability","hit_rate","brier","mae_pp","net_pct"]}/>
      <Grid rows={run.bins||[]} columns={["engine","bucket","n","probability","hit_rate"]}/>
      <h3>Sector by regime · top 100 historical groups</h3><Grid rows={run.sectors||[]} columns={["sector","regime","engine","n","net_pct","hit_rate"]}/>
      <h3>Prediction vs outcome · mean per forecast by signal year</h3><Grid rows={run.years} columns={["year","n","expected","actual","error","probability","hit_rate"]}/>
      <h3>Conditions · top 100 by mean net return (%)</h3><Grid rows={run.groups} columns={["sector","symbol","engine","regime","n","net"]}/>
    </>:<p>No trial selected. Review data and tariff coverage before starting a local run.</p>}
    </div>
  </section>
}
