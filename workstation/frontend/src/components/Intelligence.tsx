import React,{useEffect,useState} from "react";
import {api,downloadText,fmtNum} from "../api";
import {EChartBox} from "./EChartBox";
import {Activity,Reading} from "./ResearchDisplay";

const post=(path:string,body:unknown={})=>api("intelligence/"+path,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
const templates:Record<string,[string,string,number]>={
  GOLD:["TITAN","Higher gold prices may reduce jewellery demand and weigh on subsequent equity returns.",-1],
  BRENT:["ASIANPAINT","Higher crude prices may increase input costs and weigh on subsequent equity returns.",-1],
  USDINR:["INFY","A weaker rupee may improve export realisations and subsequent equity returns.",1],
  US10Y:["HDFCBANK","Higher US yields may tighten global financing conditions and weigh on subsequent equity returns.",-1]
};
const today=new Intl.DateTimeFormat("sv-SE",{timeZone:"Asia/Kolkata"}).format(new Date());
function Source({row}:{row:any}){
  if(!row)return null;
  const url=row.url||row.source||row.source_url;
  return <details className="qd-proof"><summary>{row.event_day||row.period||row.src} · {row.label||row.locator||"Membership"} · Evidence</summary>
    {url?.startsWith("https://")&&<a href={url} target="_blank" rel="noreferrer">Open original source ↗</a>}
    <pre>{JSON.stringify(row,null,2)}</pre></details>
}

export function Intelligence(){
 const [symbol,pick]=useState("TITAN"),[day,date]=useState(today),[knowledge,received]=useState("");
 const [obj,set]=useState<any>(),[list,registry]=useState<any>({cases:[],counts:{}}),[error,fail]=useState(""),[busy,activity]=useState("");
 const [point,inspect]=useState<any>(),[driver,factor]=useState("GOLD"),[reason,why]=useState(templates.GOLD[1]),[sign,direction]=useState(-1),[lag,delay]=useState(1);
 const [file,open]=useState<any>(),[note,write]=useState(""),[search,find]=useState(""),[question,ask]=useState(""),[reply,answer]=useState<any>();
 const [nodes,options]=useState<any[]>([]);
 const [offset,move]=useState(0);

 useEffect(()=>{
  let stale=false;
  set(undefined);inspect(null);answer(null);fail("");move(0);
  if(!day)return;
  api("intelligence/object?"+new URLSearchParams({symbol,as_of:day,...(knowledge?{knowledge}:{})})).then(o=>{if(!stale){set(o);options(o.nodes)}}).catch(e=>{if(!stale)fail(String(e))});
  return ()=>{stale=true}
 },[symbol,day,knowledge]);
 async function reload(id?:string){
   registry(await api("intelligence/cases"));
   if(id)open(await api("intelligence/cases/"+id))
 }
 useEffect(()=>{reload().catch(e=>fail(String(e)))},[]);
 async function work(label:string,job:()=>Promise<any>){
  activity(label);fail("");
  try{await job()}catch(e){fail(String(e));await reload(file?.id).catch(()=>{})}finally{activity("")}
 }
 function target(s:string){pick(s);why("");open(null);write("")}
 const prices=obj?.series||[],events=obj?.events||[],last=prices.at(-1);
 const markers=new Map<number,any[]>();
 for(const event of events){
  if(!prices.length||event.available_at.slice(0,10)<prices[0].event_day)continue;
  const i=prices.findIndex((p:any)=>Date.parse(p.available_at)>=Date.parse(event.available_at));
  if(i>=0)markers.set(i,[...(markers.get(i)||[]),event]);
 }
 const timeline:any={grid:{left:80,right:30,top:30,bottom:65},tooltip:{trigger:"axis",renderMode:"richText"},dataZoom:[{type:"slider",bottom:4}],xAxis:{type:"category",data:prices.map((p:any)=>p.event_day)},yAxis:{type:"value",scale:true},series:[{name:last?.unit,type:"line",showSymbol:true,symbolSize:5,itemStyle:{color:"#61d5cb"},data:prices.map((p:any)=>p.val)},{name:"Release markers",type:"scatter",symbolSize:11,itemStyle:{color:"#ffc166"},data:prices.map((p:any,i:number)=>markers.has(i)?p.val:null)}]};
 const related=knowledge?[]:list.cases.filter((c:any)=>c.as_of<=day&&(c.symbol===symbol||c.driver===symbol));
 const member=obj?.roster.find((r:any)=>r.src===symbol);
 const edges:any[]=[];
 if(symbol==="NIFTY50_IDX")for(const m of (obj?.roster||[]).slice(0,8))edges.push({source:m.src,target:symbol,name:"",lineStyle:{color:"#69a8ef"}});
 if(member)edges.push({source:symbol,target:"NIFTY50_IDX",name:"reconstructed",lineStyle:{color:"#69a8ef"}});
 for(const c of related.slice(0,10))edges.push({source:c.driver,target:c.symbol,name:c.state,lineStyle:{type:"dashed",color:c.state==="rejected"?"#fe8585":"#ffbd65"},caseId:c.id});
 for(const e of events.slice(0,4))edges.push({source:e.kind+" "+e.period+" #"+e.record_id,target:symbol,name:"filing",event:e,lineStyle:{color:"#52c7b8"}});
 const graph={series:[{type:"graph",layout:"circular",roam:true,top:48,bottom:48,left:"25%",right:"25%",edgeSymbol:["none","arrow"],symbolSize:17,lineStyle:{opacity:0.83,curveness:0.13,width:2},label:{show:true,position:"bottom",color:"#e7f1ff",formatter:(p:any)=>p.name.split(" #")[0]},edgeLabel:{show:true,formatter:(p:any)=>p.data.name,color:"#b7d6ea",backgroundColor:"#0b1720"},data:[...new Set([symbol,...edges.flatMap(e=>[e.source,e.target])])].map(name=>({name,itemStyle:{color:name===symbol?"#ffc166":"#55c6ce"}})),links:edges}]};
 return <article className="qd-intel">
  <div className="qd-head"><h3>Market intelligence</h3><strong>Research only · 16:00 IST cutoff</strong></div>
  <fieldset disabled={!!busy}><div className="qd-controls">
    <label>Object<select value={symbol} onChange={e=>target(e.target.value)}>{nodes.length?nodes.map(n=><option key={n.id} value={n.id}>{n.kind} · {n.label}</option>):<option>{symbol}</option>}</select></label>
    <label>Market date<input type="date" value={day} max={today} onChange={e=>date(e.target.value)}/></label>
    <label>Local receipt cutoff (optional)<input type="date" value={knowledge} max={today} onChange={e=>received(e.target.value)}/></label>
  </div></fieldset>
  {error&&<p role="alert">{error}</p>}{busy&&<Activity label={busy}/>}{day&&!obj&&!error&&<Activity label="Reading dated market objects"/>}
  {obj&&<>
    <div className="qd-stats"><div>{symbol} · {last?.event_day||"No eligible observation"}<b>{last?fmtNum(last.val,3):"—"}</b>{last?.unit}</div>
    <div>Price observations shown<b>{prices.length}</b>Up to 252</div>
    <div>Complete dated Nifty roster<b>{obj.universe.complete?"Available":"Blocked"}</b>{knowledge?"Receipt history unavailable":obj.roster.length+" reconstructed members"}</div></div>
    <p>{knowledge?"Only series with a recorded local receipt by this date are shown. Filings and membership are hidden because their ingestion histories are incomplete.":"Market dates use recorded or estimated availability. Historical prices may be adjusted. The reconstructed roster is for inspection only."}</p>
    <details><summary>Inspect roster and publication evidence</summary>
    <p>Only {obj.universe.observed} dated entries met the cutoff. An empty roster cannot be used to trade.</p>
    {obj.universe.members.map((r:any)=><p key={r.symbol}>{r.symbol} · {r.weight_pct}% · {r.available_at}</p>)}
    {obj.roster.map((r:any)=><Source key={r.src} row={r}/>)}</details>
    <div className="qd-charts"><section><h3>Timeline · {symbol}</h3>
    {last?<EChartBox option={timeline} title="Select a session" onClickPoint={i=>inspect({row:prices[i],events:markers.get(i)||[]})}/>:<p>No eligible price series for this object and cutoff.</p>}
    <small>Amber dots mark the first displayed quote available after a disclosure. Select a point for evidence.</small></section>
    <section><h3>Relationships</h3>{edges.length?<EChartBox option={graph} title="Explore links" onClickPoint={(_,p)=>{if(p.data.caseId)work("Opening investigation",()=>reload(p.data.caseId));else {const event=p.data.event||edges.find(e=>e.source===p.name)?.event;if(event)inspect({events:[event]});else if(nodes.some(n=>n.id===p.name))target(p.name)}}}/>:<p>No recorded links. Register a hypothesis below.</p>}
    <small>Teal links are filings. Blue is reconstructed membership{symbol==="NIFTY50_IDX"?" (first eight shown)":""}. Dashed links show current research states, including rejected ideas. No link is certified.</small></section></div>
    <Source row={point?.row||last}/>{point?.events.map((e:any)=><Source key={e.record_id} row={e}/>)}
    <details><summary>Disclosure timeline · {events.length} recent records</summary>{events.map((e:any)=><Source key={e.kind+e.record_id+e.available_at} row={e}/>)}</details>
    <div className="qd-controls"><label>Ask Qwen about this dossier<input value={question} placeholder="Which filings were available by this date?" onChange={e=>ask(e.target.value)}/></label>
    <button disabled={!!busy||question.trim().length<3} onClick={()=>work("Qwen · reading selected evidence",async()=>{answer(null);answer(await post("brief",{symbol,as_of:day,knowledge:knowledge||null,question}))})}>Explain with Qwen</button></div>
    {reply&&<><Reading text={reply.text} title="Qwen interpretation · verify against sources"/><details><summary>Read-only evidence · {reply.tools.join(", ")}</summary><pre>{JSON.stringify(reply.evidence,null,2)}</pre></details></>}
    <h3>Register a hypothesis</h3>
    <div className="qd-controls">{Object.entries(templates).map(([k,v])=><button key={k} disabled={!!busy} onClick={()=>{target(v[0]);factor(k);why(v[1]);direction(v[2])}}>{k} → {v[0]}</button>)}</div>
    <p>Templates are untested ideas. {symbol in templates?"Choose a security or index as the target.":"The target is "+symbol+"."} Registering freezes the current dossier and starts no test.</p>
    <div className="qd-controls"><label>Driver<select value={driver} onChange={e=>{factor(e.target.value);why("")}}>{Object.keys(templates).map(k=><option key={k}>{k}</option>)}</select></label>
    <label>Expected sign<select value={sign} onChange={e=>direction(+e.target.value)}><option value="1">Positive</option><option value="-1">Negative</option></select></label>
    <label>Horizon in target observations<input type="number" min="1" max="20" value={lag} onChange={e=>delay(+e.target.value)}/></label></div>
    <textarea aria-label="Mechanism" placeholder="Why should the driver affect this security?" value={reason} onChange={e=>why(e.target.value)}/>
    <button className="btn-primary" disabled={!!knowledge||!!busy||symbol in templates||reason.trim().length<8||!last} onClick={()=>work("Saving investigation",async()=>{const r=await post("cases",{driver,symbol,mechanism:reason,sign,lag,as_of:day});await reload(r.id);write("")})}>Save investigation</button>
    {knowledge&&<p>Clear the local receipt cutoff to register a market-date study.</p>}
  </>}
  <h3>Investigation registry · {list.cases.length} ideas</h3>
  <p>{list.counts.complete||0} completed trials · {list.counts.failed||0} failed · {list.counts.running||0} running</p>
  <input aria-label="Search investigations" placeholder="Symbol, idea or rejected" value={search} onChange={e=>{find(e.target.value);move(0)}}/>
  {list.cases.filter((c:any)=>JSON.stringify(c).toLowerCase().includes(search.toLowerCase())).slice(offset,offset+20).map((c:any)=><p key={c.id}><button disabled={!!busy} onClick={()=>work("Opening case",async()=>{await reload(c.id);write("")})}>{c.driver} → {c.symbol} · {c.as_of} · {c.state}</button> {c.mechanism}</p>)}
  {list.cases.length>20&&<><button disabled={!offset} onClick={()=>move(offset-20)}>Previous</button><button disabled={offset+20>=list.cases.filter((c:any)=>JSON.stringify(c).toLowerCase().includes(search.toLowerCase())).length} onClick={()=>move(offset+20)}>Next</button></>}
  {file&&<section className="qd-story"><h3>{file.driver} → {file.symbol} · {file.state}</h3>
    <p>{file.mechanism} · {file.sign===1?"Positive":"Negative"} · {file.lag} observations · {file.as_of}</p>
    <button onClick={()=>downloadText("investigation-"+file.id+".json",JSON.stringify(file,null,2))}>Export case and evidence</button>
    <details><summary>Frozen evidence and revision</summary><pre>{JSON.stringify({revision:file.revision,...file.evidence},null,2)}</pre></details>
    <p>Diagnostics stop at 30 September 2024 or the case date, whichever is earlier. They compare the change in the driver with subsequent target returns. Block shuffles and date shifts test whether the pattern also appears under artificial alignment.</p>
    {file.state==="asserted"&&<button disabled={!!busy} onClick={()=>work("Running placebo controls",async()=>{await post("cases/"+file.id+"/estimate");await reload(file.id)})}>Run exploratory estimate and placebos</button>}
    {file.trials.map((t:any)=><div key={t.id}><strong>Trial {t.id} · {t.status}</strong>{t.result?.pairs?<><p>{t.result.pairs} pairs · correlation {fmtNum(t.result.r,3)} · {t.result.controls} controls</p><p>Directional tail fractions · shuffled {fmtNum(t.result.block_tail,3)} · shifted {fmtNum(t.result.shift_tail,3)}. {t.result.gate}</p></>:<p>{t.result?.error}</p>}</div>)}
    {file.decisions.map((d:any)=><p key={d.id}>{d.created.slice(0,10)} · {d.state} · {d.reason}</p>)}
    {file.state!=="rejected"&&<><textarea aria-label="Decision reason" placeholder="Record the reason for your decision" value={note} onChange={e=>write(e.target.value)}/>
    {["rejected","review"].map(action=><button key={action} disabled={!!busy||note.trim().length<4||(action==="review"&&file.state!=="estimated")} onClick={()=>work("Recording decision",async()=>{await post("cases/"+file.id+"/decision",{action,reason:note});await reload(file.id);write("")})}>{action==="review"?"Keep for further review":"Reject and retain"}</button>)}</>}
  </section>}
 </article>
}
