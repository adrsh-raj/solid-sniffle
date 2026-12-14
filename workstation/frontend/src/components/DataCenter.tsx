import React, {useEffect, useState} from "react";
import {api, downloadText} from "../api";

type Dataset = {
  dataset_id:string; category:string; source_name:string; licence:string; source_url:string;
  start_date:string; end_date:string; actual_obs:number; expected_obs:number|null;
  completeness_pct:number|null; policy:string; sha256:string; last_updated:string;
};
type Registry = {datasets:Dataset[]; failures:{dataset_id:string; reason:string}[]};
type RecordRow = Record<string,string|number|boolean|null>;

function Preview({item}:{item:Dataset}){
  const [rows,set]=useState<RecordRow[]>(),[error,fail]=useState("");
  useEffect(()=>{
    let active=true;
    api<RecordRow[]>("data-center/"+encodeURIComponent(item.dataset_id)).then(r=>{if(active)set(r)})
      .catch(e=>{if(active)fail(String(e))});
    return ()=>{active=false};
  },[item.dataset_id]);
  const columns=Object.keys(rows?.[0]||{}).filter(k=>!k.includes("sha256")&&!k.includes("ingested_at")&&k!=="day");
  columns.unshift("day");
  return <article style={{overflowWrap:"anywhere"}}>
    <h3>{item.source_name}</h3>
    <p>{item.policy.split(" Hash covers")[0]} · {item.licence}</p>
    <details><summary>Source and checksum · {item.last_updated.slice(0,10)}</summary>
      {item.source_url.startsWith("https://")?<a href={item.source_url} target="_blank" rel="noreferrer">Source file ↗</a>:<p>Derived from {item.source_url}</p>}
      <p>SHA-256 · {item.sha256}</p><p>{item.policy}</p>
    </details>
    {error?<p role="alert">{error}</p>:!rows?<progress/>:<>
      <p>Latest {rows.length} records · observation dates</p>
      <div className="qd-grid"><table><thead><tr>{columns.map(c=><th key={c}>{c.replaceAll("_"," ")}</th>)}</tr></thead>
        <tbody>{rows.map((r,i)=><tr key={i}>{columns.map(c=><td key={c}>{c==="day"?String(r[c]).slice(0,10):String(r[c]??"—")}</td>)}</tr>)}</tbody>
      </table></div></>}
  </article>;
}

export function DataCenter(){
  const [report,set]=useState<Registry>(),[q,search]=useState(""),[group,select]=useState("All"),[id,pick]=useState(""),[error,fail]=useState("");
  useEffect(()=>{api<Registry>("data-center").then(set).catch(e=>fail(String(e)))},[]);
  if(error)return <p role="alert">{error}</p>;
  if(!report)return <progress/>;
  const rows=report.datasets.filter(r=>(group==="All"||r.category===group)&&
    (r.dataset_id+" "+r.source_name).toLowerCase().includes(q.trim().toLowerCase()));
  const item=rows.find(r=>r.dataset_id===id);
  return <section className="qd-story">
    <div className="qd-head"><h3>Data intelligence center</h3><strong>Research only</strong></div>
    <p>Explore original archives and derived tables. Rows overlap across datasets. Coverage measures only the stated window. A dash means the expected count is unknown.</p>
    {report.failures.map(e=><p role="alert" key={e.dataset_id}>{e.dataset_id} · {e.reason} · Previous data may be stale.</p>)}
    {!report.datasets.length?<p>Run <code>bash start-quantdesk.sh data-center --sync</code> to load sources.</p>:<>
      <div className="qd-controls">
        <label>Find a dataset<input value={q} onChange={e=>search(e.target.value)} placeholder="Gold, delivery, CPI…"/></label>
        <select aria-label="Category" value={group} onChange={e=>select(e.target.value)}>
          {["All","P0 Equities","P1 Flows & macro","P2 Gold & yields","P3 Alternative"].map(s=><option key={s} value={s.split(" ")[0]}>{s}</option>)}
        </select>
        <button onClick={()=>downloadText("data-registry.json",JSON.stringify(report,null,2))}>Export registry</button>
      </div>
      {item&&<Preview key={item.dataset_id} item={item}/>}
      <p>{rows.length} tables · choose a dataset for a preview</p>
      <div className="qd-grid"><table><thead><tr>{["Dataset","Source","Start","End","Rows","Expected","Coverage"].map(c=><th key={c}>{c}</th>)}</tr></thead>
        <tbody>{rows.map(r=><tr key={r.dataset_id}><td><button aria-pressed={r===item} onClick={()=>pick(r.dataset_id)}>{r.dataset_id}</button></td>
        <td style={{maxWidth:320,whiteSpace:"normal"}}>{r.source_name}</td><td>{r.start_date}</td><td>{r.end_date}</td>
        <td>{r.actual_obs.toLocaleString("en-IN")}</td><td>{r.expected_obs?.toLocaleString("en-IN")??"—"}</td>
        <td>{r.completeness_pct==null?"—":r.completeness_pct.toFixed(2)+"%"}</td></tr>)}</tbody>
      </table></div>
    </>}
  </section>;
}
