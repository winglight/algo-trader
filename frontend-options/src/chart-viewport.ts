export type ChartPoint={time:number,value:number,label:string};
export type ChartRange={from:number,to:number};
export const intervalMs=(timeframe:string)=>timeframe==='tick'?0:timeframe==='5Min'?300000:60000;
/** Display aggregation only: last observed quote per bucket, never synthetic trades. */
export function aggregateQuotes(points:ChartPoint[],interval:number):ChartPoint[]{
  const ordered=points.filter(p=>Number.isFinite(p.time)&&Number.isFinite(p.value)).slice().sort((a,b)=>a.time-b.time);
  const buckets=new Map<number,ChartPoint>();
  for(const p of ordered){const time=interval?Math.floor(p.time/interval)*interval:p.time;buckets.set(time,{...p,time});}
  return [...buckets.values()];
}
/** Start at common observed coverage, not a fabricated minute before the first tick. */
export function commonRange(groups:number[][],interval:number):ChartRange|undefined{
  const ranges=groups.map(g=>g.filter(Number.isFinite)).filter(g=>g.length).map(g=>({from:Math.min(...g),to:Math.max(...g)}));
  if(!ranges.length)return;
  const to=Math.max(...ranges.map(r=>r.to));
  const overlap=Math.max(...ranges.map(r=>r.from));
  const from=Math.min(overlap,to);
  const pad=Math.max(interval*.4,(to-from)*.025,1);
  return {from:from-pad,to:to+pad};
}
export function zoomRange(range:ChartRange,factor:number,anchor:number,minSpan:number):ChartRange{
  anchor=Math.max(0,Math.min(1,anchor));
  const old=range.to-range.from,span=Math.max(minSpan,Math.min(86400000*30,old*factor)),center=range.from+old*anchor;
  return {from:center-span*anchor,to:center+span*(1-anchor)};
}
