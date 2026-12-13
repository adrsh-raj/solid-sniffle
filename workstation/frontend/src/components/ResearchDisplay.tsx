import React,{useEffect,useState} from "react";
import {api} from "../api";

export function Activity({label,done=0,total=0,job}:{label:string,done?:number,total?:number,job?:string}){
  const [seconds,elapsed]=useState(0);
  const [step,setStep]=useState<any>({});
  useEffect(()=>{
    let live=true, polling=false;
    const since=Date.now();
    const clock=window.setInterval(async()=>{
      elapsed(Math.floor((Date.now()-since)/1000));
      if(!job||polling)return;
      polling=true;
      try{
        const next=await api("discovery/research/progress/"+job);
        if(live&&next.stage)setStep(next);
      }catch{/* POST remains authoritative if progress is temporarily offline. */}
      finally{polling=false}
    },1000);
    return ()=>{live=false;clearInterval(clock)};
  },[job]);
  const n=step.done??done, max=step.total??total;
  return <div className="qd-activity" role="status">
    <span aria-hidden="true"/><b>{step.stage||label}</b>
    <small>{max>0&&`${n}/${max} · ${Math.floor(100*n/max)}% · `}{Math.floor(seconds/60)}m {seconds%60}s</small>
    <progress aria-label={step.stage||label} max={max||1} value={max?n:undefined}/>
  </div>
}

function rich(line:string){
  return line.split(/(\*\*[^*]+\*\*|₹\s?[\d,.]+(?:\s*(?:crore|cr|million|billion))?|[+−-]?\d+(?:\.\d+)?%|\bFY\s?\d{2,4}(?:[-–]\d{2})?\b)/gi)
    .map((part,i)=>i%2?<strong key={i}>{part.replace(/\*\*/g,"")}</strong>:part);
}

export function Reading({text,title="Qwen · Research notes"}:{text?:string,title?:string}){
  if(!text)return null;
  const lines=text.split(/\n+|(?=•\s)/).map(s=>s.trim()).filter(Boolean);
  return <section className="qd-reading">
    <header>{title}</header>
    {lines.map((line,i)=>{
      if(/^#{1,5} /.test(line))return <h4 key={i}>{rich(line.replace(/^#+ /,""))}</h4>;
      if(/^[-*•] /.test(line))return <div className="qd-bullet" key={i}>{rich(line.slice(2))}</div>;
      const chunks=line.length>410?line.split(/(?<=[.!?])\s+(?=[A-Z0-9])/):[line];
      return <React.Fragment key={i}>{chunks.map((chunk,j)=><p key={j}>{rich(chunk)}</p>)}</React.Fragment>
    })}
  </section>
}
