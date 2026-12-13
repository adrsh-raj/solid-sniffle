import React,{useState} from "react";
import {fmtNum} from "../api";

const names:Record<string,string>={BRENT_ICE_CONT:"Brent crude",NIFTY50_INDEX:"Nifty 50"};
export function seriesName(id:string, fallback:string){
  return names[id] || (id||fallback).replaceAll("_"," ");
}
export function measure(value:number,unit:string){
  if(!Number.isFinite(value))return "—";
  return unit==="% daily return"?(value>0?"+":"")+fmtNum(value,3)+"%":fmtNum(value,4)+" "+(unit||"");
}

export function EvidenceGuide({points,x,y}:{points:any[],x:string,y:string}){
  const [threshold,choose]=useState(2);
  if(!points.length)return null;
  const daily=points.every(p=>p.x_unit==="% daily return"&&p.y_unit==="% daily return"&&Number.isFinite(p.x)&&Number.isFinite(p.y));
  if(!daily)return <section className="qd-story"><h3>Reading this comparison</h3>
    <p>Each row pairs {x} ({points[0].x_unit}) with {y} ({points[0].y_unit}). Only matched observations enter the calculation. Select an observation under Sources to inspect the original values.</p></section>;
  const subset=points.filter(p=>threshold===0?p.x>0:p.x>=threshold);
  const declines=(items:any[])=>items.filter(p=>p.y<0).length;
  const falls=declines(subset);
  const same=points.every(p=>p.date===p.target_date);
  const prior=points.every(p=>p.x_prior_to_y===true);
  return <section className="qd-story" data-testid="return-guide">
    <div className="qd-head"><h3>What happened to {y} when {x} rose?</h3>
      <label>Define a rise <select aria-label="Define a rise" value={threshold} onChange={e=>choose(Number(e.target.value))}>
        {[0,1,2,3,5].map(n=><option key={n} value={n}>{n?"At least "+n+"%":"Any gain"}</option>)}</select></label></div>
    {subset.length?<><p>On <strong>{subset.length.toLocaleString("en-IN")}</strong> matched dates, {x} rose {threshold?"by at least "+threshold+"%":"above its previous close"}. {y} fell {same?"on the same date":"on the paired target date"} in <strong>{falls} of those {subset.length} cases</strong>.</p>
      <div className="qd-stats">
        <div>Fall rate after filtering<b>{fmtNum(100*falls/subset.length,1)}%</b></div>
        <div>Fall rate across all {fmtNum(points.length)} pairs<b>{fmtNum(100*declines(points)/points.length,1)}%</b></div>
        <div>Average {y} move in filtered pairs<b>{measure(subset.reduce((a,p)=>a+p.y,0)/subset.length,"% daily return")}</b></div>
      </div></>:<p>No matched dates meet this threshold.</p>}
    <p>{!prior?"The data does not establish that "+x+" was observed first. ":""}These counts describe co-movement. They cannot establish the cause or measure investor sentiment. The threshold changes only this comparison.</p>
  </section>
}

export function RowGuide({row,x,y}:{row:any,x:string,y:string}){
  if(!row)return null;
  if(row.status==="excluded")return <p><strong>{row.date} was excluded.</strong> {row.detail||String(row.reason||"Missing data").replaceAll("_"," ")}. This row did not enter the calculation.</p>;
  return <p><strong>{row.date}</strong> · {x} recorded <strong>{measure(row.x,row.x_unit)}</strong> and {y} recorded <strong>{measure(row.y,row.y_unit)}</strong>{row.target_date&&row.target_date!==row.date?" on "+row.target_date:""}. {row.x_unit==="% daily return"&&row.y_unit==="% daily return"&&row.x*row.y!==0?(row.x*row.y>0?"Both moved in the same direction.":"They moved in opposite directions."):""}</p>;
}
