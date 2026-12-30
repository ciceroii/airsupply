"use strict";
const $ = id => document.getElementById(id);
const params = new URLSearchParams(location.search);
const address = params.get("address");
const metrics = {
  mean_hours: ["Average recorded mask-on hours", " h"],
  mean_events: ["Average recorded respiratory events per recorded night", ""],
  pressure_raw_mean: ["Sample-weighted mean pressure (raw; units unverified)", ""],
  leak_raw_mean: ["Sample-weighted mean leak (raw; units unverified)", ""]
};
const signals = {
  pressure: "TherapyOneMinutePeriodic-InspiratoryPressure",
  leak: "TherapyOneMinutePeriodic-Leak",
  resp: "TherapyEvents-RespiratoryEvent",
  status: "UsageEvents-TherapyStatusEvent"
};
let meta, report, night, page = 0, rangeRequest = 0, nightRequest = 0;
const pageSize = 12, dayMs = 86400000;
const num = (v, digits = 1) => v == null || !Number.isFinite(v) ? "—" : v.toLocaleString(undefined, {maximumFractionDigits: digits});
const hours = v => v == null || !Number.isFinite(v) ? "—" : Math.floor(Math.round(v*60)/60)+"h "+String(Math.round(v*60)%60).padStart(2,"0")+"m";
const dateMs = d => Date.parse(d + "T00:00:00Z");
const dateString = ms => new Date(ms).toISOString().slice(0,10);
const shortDate = d => new Date(dateMs(d)).toLocaleDateString(undefined,{day:"numeric",month:"short",year:"2-digit",timeZone:"UTC"});
const set = (id, text) => { $(id).textContent = text; };
function url(path, values={}) {
  const query=new URLSearchParams(values);
  if(address) query.set("address",address);
  return path+"?"+query;
}
async function get(path, values) {
  const res=await fetch(url(path,values),{cache:"no-store"});
  const data=await res.json();
  if(!res.ok) throw new Error(data.error||"Request failed");
  return data;
}
function error(msg) { $("error").hidden=!msg; set("error",msg||""); }
function disabledDates(){
  for(const id of ["from","through","night-date"]){
    $(id).min=meta.first_night||"";$(id).max=meta.last_night||"";
  }
}
function localTime(ts,tz=meta?.timezone) {
  if(!ts) return "—";
  return new Intl.DateTimeFormat(undefined,{timeZone:tz||"UTC",hour:"2-digit",minute:"2-digit",hourCycle:"h23",day:"numeric",month:"short"}).format(new Date(ts));
}
function renderKpis(){
  const s=report.summary;
  set("nights",num(s.recorded_nights,0));
  set("night-coverage",num(report.calendar_nights,0)+" calendar nights in range");
  set("mean-hours",hours(s.mean_hours));set("usage-coverage",num(s.usage_nights,0)+" nights with usage");
  set("total-hours",s.total_hours==null?"—":num(s.total_hours)+" h");
  set("events",num(s.recorded_events,0));set("event-coverage",num(s.event_nights,0)+" nights · not AHI");
  set("range-status",report.start+" to "+report.end+" · "+s.provisional_nights+" provisional night(s).");
}
function cell(row,val){const td=document.createElement("td");td.textContent=val;row.append(td);return td;}
function renderTable(){
  const periods=report.periods.slice().reverse();
  const maxPage=Math.max(0,Math.ceil(periods.length/pageSize)-1);page=Math.min(page,maxPage);
  const body=$("periods");body.replaceChildren();
  for(const p of periods.slice(page*pageSize,(page+1)*pageSize)){
    const tr=document.createElement("tr");const date=cell(tr,shortDate(p.period));
    if(report.group==="night"){
      const b=document.createElement("button");b.textContent=p.period;b.onclick=()=>showNight(p.period,true);date.replaceChildren(b);
    }
    cell(tr,num(p.recorded_nights,0));cell(tr,hours(p.mean_hours));cell(tr,p.total_hours==null?"—":num(p.total_hours)+" h");
    cell(tr,num(p.recorded_events,0));cell(tr,num(p.pressure_raw_mean,3));cell(tr,num(p.leak_raw_mean,3));body.append(tr);
  }
  if(!periods.length){const tr=document.createElement("tr");const td=cell(tr,"No archived records in this range");td.colSpan=7;body.append(tr);}
  set("page-label",num(periods.length? page+1:0,0)+" / "+num(periods.length?maxPage+1:0,0));
  $("prev-page").disabled=page===0;$("next-page").disabled=page>=maxPage;
}
function setupCanvas(canvas){
  const r=canvas.getBoundingClientRect();if(!r.width||!r.height)return null;
  const ratio=Math.min(devicePixelRatio||1,2);canvas.width=Math.round(r.width*ratio);canvas.height=Math.round(r.height*ratio);
  const ctx=canvas.getContext("2d");ctx.scale(ratio,ratio);
  const style=getComputedStyle(canvas);
  ctx.font="11px system-ui";ctx.textBaseline="middle";
  return {ctx,w:r.width,h:r.height,ink:style.getPropertyValue("--ink").trim(),muted:style.getPropertyValue("--muted").trim(),line:style.getPropertyValue("--line").trim(),accent:style.getPropertyValue("--accent").trim(),blue:style.getPropertyValue("--blue").trim()};
}
function plot(canvas,points,domain,opts={}){
  const d=setupCanvas(canvas);if(!d)return null;
  const {ctx,w,h,muted,line,accent,blue}=d;
  const left=53,right=12,top=12,bottom=33,plotW=w-left-right,plotH=h-top-bottom;
  if(plotW<10||plotH<10)return null;
  const finite=points.filter(p=>Number.isFinite(p.y)&&Number.isFinite(p.x));
  if(!finite.length){ctx.fillStyle=muted;ctx.textAlign="center";ctx.fillText("No recorded values in this range",w/2,h/2);return null;}
  const ymin=opts.zero?Math.min(0,...finite.map(p=>p.y)):Math.min(...finite.map(p=>p.y));
  const ymax=Math.max(...finite.map(p=>p.y));const span=(ymax-ymin)||Math.max(1,Math.abs(ymax)*.1);
  const min=opts.zero?ymin:ymin-span*.06,max=ymax+span*.12;
  const [x0,x1]=domain||[finite[0].x,finite[finite.length-1].x];
  const x=v=>left+(v-x0)/((x1-x0)||1)*plotW;
  const y=v=>top+(max-v)/(max-min)*plotH;
  ctx.strokeStyle=line;ctx.fillStyle=muted;ctx.lineWidth=1;
  for(let i=0;i<=4;i++){const val=min+(max-min)*i/4,py=y(val);ctx.beginPath();ctx.moveTo(left,py);ctx.lineTo(w-right,py);ctx.stroke();ctx.textAlign="right";ctx.fillText(num(val,2),left-7,py);}
  const ticks=w<430?3:5;
  for(let i=0;i<ticks;i++){const value=x0+(x1-x0)*i/(ticks-1),px=x(value);ctx.textAlign=i===0?"left":i===ticks-1?"right":"center";ctx.fillText(opts.xLabel?opts.xLabel(value):shortDate(dateString(value)),px,h-13);}
  ctx.fillStyle=opts.color==="blue"?blue:accent;ctx.strokeStyle=ctx.fillStyle;ctx.lineWidth=1.7;
  if(opts.bars){
    const step=opts.step||dayMs,bar=Math.max(1,Math.min(26,plotW*step/((x1-x0)||step)*.66));
    for(const p of finite){const base=y(Math.max(min,0));const py=y(p.y);ctx.fillRect(x(p.x)-bar/2,Math.min(base,py),bar,Math.max(1,Math.abs(base-py)));}
  }else{
    let previous=null;ctx.beginPath();
    for(const p of finite){
      if(previous&&(!opts.gap||p.x-previous.x<=opts.gap))ctx.lineTo(x(p.x),y(p.y));else ctx.moveTo(x(p.x),y(p.y));previous=p;
    }
    ctx.stroke();if(finite.length<90)for(const p of finite){ctx.beginPath();ctx.arc(x(p.x),y(p.y),2.3,0,Math.PI*2);ctx.fill();}
  }
  return {finite,x,domain:[x0,x1],left,plotW};
}
function drawTrend(){
  if(!report)return;
  const metric=$("metric").value,[label,suffix]=metrics[metric];
  set("chart-caption",label+(report.group==="night"?"":" · per "+report.group));
  const points=report.periods.map(p=>({x:dateMs(p.period),y:p[metric],p}));
  const step=({night:1,week:7,month:30,year:365})[report.group]*dayMs;
  const start=points.length?Math.min(dateMs(report.start),points[0].x):dateMs(report.start);
  const end=points.length?Math.max(dateMs(report.end),points[points.length-1].x):dateMs(report.end);
  const canvas=$("trend");const view=plot(canvas,points,[start-step*.5,end+step*.5],{zero:true,bars:true,step});
  if(!view){canvas.onclick=null;canvas.onpointermove=null;set("trend-selection","");return;}
  const show=(e,click)=>{
    const wanted=view.domain[0]+((e.clientX-canvas.getBoundingClientRect().left-view.left)/view.plotW)*(view.domain[1]-view.domain[0]);
    const near=view.finite.reduce((a,b)=>Math.abs(b.x-wanted)<Math.abs(a.x-wanted)?b:a);
    set("trend-selection",near.p.period+" · "+num(near.y,3)+suffix+" · "+near.p.recorded_nights+" recorded night(s)");
    if(click&&report.group==="night")showNight(near.p.period,true);
  };
  canvas.onpointermove=e=>show(e,false);canvas.onclick=e=>show(e,true);
}
let chosenPreset="30";
async function loadRange(){
  const req=++rangeRequest;const start=$("from").value,end=$("through").value,group=$("group").value;
  if(!start||!end||start>end){error("Choose a valid date range.");return;}
  set("range-status","Loading selected range…");error("");
  try{
    const data=await get("api/archive/overview",{start,end,group});if(req!==rangeRequest)return;
    report=data;page=0;renderKpis();renderTable();drawTrend();$("export-range").href=url("api/archive/export",{format:"nightly",start,end});
  }catch(e){if(req===rangeRequest){error(e.message);set("range-status","Could not load selected range.");}}
}
function selectPreset(days){
  if(!meta?.last_night)return;
  chosenPreset=days;const end=dateMs(meta.last_night),first=dateMs(meta.first_night);
  $("through").value=meta.last_night;$("from").value=days==="all"?meta.first_night:dateString(Math.max(first,end-(Number(days)-1)*dayMs));
  $("group").value=days==="all"||Number(days)>=365?"month":Number(days)>=90?"week":"night";
  for(const b of document.querySelectorAll("[data-days]"))b.setAttribute("aria-pressed",String(b.dataset.days===days));
  loadRange();
}
function renderNight(){
  if(!night)return;
  const r=night.night,detail=night.detail||{};
  set("night-status",r.night_date+(r.provisional?" · provisional":" · closed")+" · "+r.timezone);
  const summary=$("night-summary");summary.replaceChildren();
  for(const [label,value] of [["Estimated mask-on time",hours(r.usage_seconds==null?null:r.usage_seconds/3600)],["Recorded events",num(r.recorded_event_count,0)],["Sessions",num(r.session_count,0)]]){
    const box=document.createElement("div"),cap=document.createElement("span"),v=document.createElement("strong");cap.className="label";cap.textContent=label;v.textContent=value;box.append(cap,v);summary.append(box);
  }
  $("night-content").hidden=false;
  for(const [name,color] of [["pressure","blue"],["leak","accent"]]){
    const records=detail[signals[name]]||[],points=records.map(v=>({x:Date.parse(v.timestamp),y:v.value}));
    const from=Date.parse(r.window_start),to=Date.parse(r.window_end);
    plot($(name+"-chart"),points,[from,to],{gap:180000,xLabel:v=>new Intl.DateTimeFormat(undefined,{timeZone:r.timezone,hour:"2-digit",minute:"2-digit",hourCycle:"h23"}).format(new Date(v)),color});
    set(name+"-status",records.length?num(records.length,0)+" archived samples · gaps indicate unavailable readings":"No detailed samples retained for this night.");
  }
  const events=[...(detail[signals.resp]||[]).map(e=>({...e,signal:"Respiratory"})),...(detail[signals.status]||[]).map(e=>({...e,signal:"Mask status"}))].sort((a,b)=>a.timestamp.localeCompare(b.timestamp));
  const body=$("event-rows");body.replaceChildren();
  for(const e of events){const tr=document.createElement("tr");cell(tr,localTime(e.timestamp,r.timezone));cell(tr,e.signal);cell(tr,e.kind);body.append(tr);}
  set("event-status",night.detail_truncated?"Some detail exceeds the per-night response limit. Use the raw CSV export for all markers.":events.length?num(events.length,0)+" raw markers (not a count of apneas).":"No detailed markers retained for this night.");
}
async function showNight(date,scroll=false){
  if(!date)return;const req=++nightRequest;$("night-date").value=date;set("night-status","Loading "+date+"…");$("night-content").hidden=true;night=null;
  try{const data=await get("api/archive/night",{date});if(req!==nightRequest)return;night=data;renderNight();if(scroll)$("night-panel").scrollIntoView({behavior:"smooth",block:"start"});}
  catch(e){if(req===nightRequest)set("night-status",e.message);}
}
document.querySelectorAll("[data-days]").forEach(b=>b.onclick=()=>selectPreset(b.dataset.days));
$("range-form").onsubmit=e=>{e.preventDefault();chosenPreset=null;document.querySelectorAll("[data-days]").forEach(b=>b.setAttribute("aria-pressed","false"));loadRange()};
$("group").onchange=loadRange;$("metric").onchange=drawTrend;
$("prev-page").onclick=()=>{page--;renderTable()};$("next-page").onclick=()=>{page++;renderTable()};
$("night-form").onsubmit=e=>{e.preventDefault();showNight($("night-date").value)};
$("export-nights").href=url("api/archive/export",{format:"nightly"});$("export-raw").href=url("api/archive/export",{format:"detail"});
let resizeTimer;
window.addEventListener("resize",()=>{clearTimeout(resizeTimer);resizeTimer=setTimeout(()=>{drawTrend();if(night)renderNight();},100)});
(async()=>{
  try{
    meta=await get("api/archive/overview",{group:"year"});
    set("archive-meta",meta.archive_count.toLocaleString()+" archived nights · "+meta.timezone+(meta.last_successful_sync?" · synced "+localTime(meta.last_successful_sync):""));
    if(!meta.archive_count){set("range-status","No archived nightly records. Sync history in AirSupply first.");return;}
    disabledDates();selectPreset(chosenPreset);showNight(meta.last_night);
  }catch(e){error(e.message);set("archive-meta","Archive unavailable");}
})();
