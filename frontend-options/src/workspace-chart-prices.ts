import type {ChartRange} from './chart-viewport';
type Row=Record<string,any>;
type Escape=(value:unknown)=>string;
type Point={time:number,value:number,label:string};
export type PriceReference={value:unknown,label:string,color?:string,input?:string,legId?:string,kind?:string,scope?:string,groupId?:string,lineStyle?:'solid'|'dashed'};
const timestamp=(value:unknown)=>Date.parse(String(value));
const finite=(value:unknown)=>value!==null && value!==undefined && String(value).trim()!=='' && Number.isFinite(Number(value));
const et=(value:unknown)=>new Date(String(value)).toLocaleString('zh-CN',{timeZone:'America/New_York',hour12:false});
const axisTime=(value:number,seconds=false)=>new Date(value).toLocaleTimeString('zh-CN',{timeZone:'America/New_York',hour12:false,hour:'2-digit',minute:'2-digit',...(seconds?{second:'2-digit' as const}:{})});
const referenceList=(values:PriceReference[],esc:Escape)=>`<div class="chart-reference-values">${values.filter(r=>finite(r.value)).map(r=>`<span style="color:${r.color||'#4d6cd8'}">${esc(r.label)} <b>${esc(r.value)}</b></span>`).join('')}</div>`;

export function chartReferences(workspace:HTMLElement,spec:Row,item:Row,legId?:string):PriceReference[]{
  const draftMode=!item.plan?.spec || !!item.draft && item.draft.spec.plan_version!==item.plan.version;
  const card=legId?Array.from(workspace.querySelectorAll<HTMLElement>('[data-leg]')).find(card=>card.dataset.leg===legId&&(!card.closest('[data-market-owner]')||card.closest('[data-market-owner]')===workspace)):null;
  const value=(name:string,saved:unknown)=>draftMode?(card||workspace).querySelector<HTMLInputElement|HTMLSelectElement>(`[name="${name}"]`)?.value??saved:saved;
  const ref=legId?spec.exit_policy?.rule?.leg_prices?.find((r:Row)=>r.leg_id===legId):null;
  const entry=legId?item.plan_reference_snapshot?.legs?.find((r:Row)=>r.leg_id===legId)?.entry_reference_price:spec.order_policy?.entry_signed_limit;
  const mode=draftMode?workspace.querySelector<HTMLSelectElement>('#exit-rule')?.value:spec.exit_policy?.rule?.mode;
  const keep=draftMode?workspace.querySelector<HTMLInputElement>('[name="keep-tp"]')?.checked:spec.exit_policy?.rule?.keep_take_profit;
  return [
    {value:value(legId?'leg-entry':'order_policy.entry_signed_limit',ref?.entry??entry),label:draftMode?'计划入场参考':'确认入场参考',color:'#4d6cd8',input:legId?'leg-entry':undefined,legId,kind:'entry',scope:'plan'},
    {value:value(legId?'leg-stop':'exit_policy.initial_stop_value',legId?ref?.stop:spec.exit_policy?.initial_stop_value),label:'初始 SL 参考',color:'#d45d64',input:legId?'leg-stop':undefined,legId,kind:'stop',scope:'plan'},
    {value:value(legId?'leg-take_profit':'exit_policy.take_profit_value',legId?ref?.take_profit:spec.exit_policy?.take_profit_value),label:mode?.startsWith('trail')&&!keep?'TP 参考（未启用）':'TP 参考',color:'#16816c',input:legId?'leg-take_profit':undefined,legId,kind:'take_profit',scope:'plan'},
  ];
}

export function actualChartReferences(snapshot:Row|null,kind:'leg'|'net'|'underlying',observed:boolean,legId?:string):PriceReference[]{
  const result:PriceReference[]=[],protection=snapshot?.protection,active=observed && protection?.active;
  if(kind==='leg'){
    const owned=snapshot?.position?.positions?.find((leg:Row)=>leg.leg_id===legId);
    if(owned?.signed_contracts)result.push({value:owned.entry_average,label:'本轮持仓入场均价',color:'#ad7c36',kind:'average',scope:'actual',legId});
    if(active){result.push({value:protection.leg_stops?.[legId!],label:'有效逐腿 SL',color:'#ce465a',kind:'stop',scope:'protection',legId});
      const rule=protection.exit_policy?.rule;if(rule?.mode==='any'){const leg=rule.leg_prices?.find((r:Row)=>r.leg_id===legId);result.push({value:leg?.take_profit,label:'有效逐腿 TP',color:'#16816c',kind:'take_profit',scope:'protection',legId});}
    }
  }else if(active){result.push({value:kind==='net'?protection.effective_stop_value:protection.underlying_stop,label:kind==='net'?'有效组合 SL':'有效底层 SL',color:'#ce465a',kind:'stop',scope:'protection'});
    const rule=protection.exit_policy?.rule;if(kind==='net'&&(!rule||rule.mode==='net'||rule.mode?.startsWith('trail')&&rule.keep_take_profit))result.push({value:protection.exit_policy?.take_profit_value,label:'有效组合 TP',color:'#16816c',kind:'take_profit',scope:'protection'});
  }
  return result;
}

/** Current facts replace duplicate retained reference lines; plan comparison is opt-in. */
export function composeChartReferences(plan:PriceReference[],actual:PriceReference[],editable:PriceReference[],active:boolean,showPlans=false):PriceReference[]{
  if(!active)return plan;
  actual=actual.filter(r=>finite(r.value));editable=editable.filter(r=>finite(r.value));
  const key=(r:PriceReference)=>`${r.scope||''}:${r.kind||''}:${r.legId||''}`;
  const result=[...actual.filter(r=>!editable.some(e=>key(e)===key(r))),...editable.map(e=>{const fact=actual.find(r=>key(r)===key(e));return fact?{...e,value:fact.value}:e;})];
  if(showPlans)result.push(...plan.map(r=>({...r,input:undefined,label:'计划对照 · '+r.label})));
  return result;
}

export function bindReferenceDrag(workspace:HTMLElement,signal:AbortSignal){
  const dispatch=(line:SVGElement,value:number)=>workspace.dispatchEvent(new CustomEvent('workspace-price-edit',{detail:{legId:line.dataset.priceLeg||undefined,kind:line.dataset.priceKind,scope:line.dataset.priceScope||'plan',groupId:line.dataset.priceGroup,input:line.dataset.priceInput,value:value.toFixed(2)}}));
  workspace.addEventListener('pointerdown',event=>{
    const line=(event.target as Element).closest<SVGElement>('[data-price-input]');if(!line||line.closest('[data-market-owner]')&&line.closest('[data-market-owner]')!==workspace)return;
    const svg=line.closest('svg')!,rect=svg.getBoundingClientRect(),low=Number(svg.dataset.priceLow),high=Number(svg.dataset.priceHigh),height=Number(svg.getAttribute('viewBox')?.trim().split(/\s+/)[3])||240,top=Number(svg.dataset.priceTop||20),bottom=Number(svg.dataset.priceBottom||height-30);
    if(!rect.height || !Number.isFinite(low+high))return;
    event.preventDefault();let value=Number(line.dataset.priceValue),moved=false;
    const move=(e:PointerEvent)=>{moved=true;const y=(e.clientY-rect.top)/rect.height*height;value=low+(bottom-y)/(bottom-top)*(high-low);if(line.dataset.priceLeg)value=Math.max(.01,value);line.style.opacity='.65';line.setAttribute('stroke','#8b62c5');line.setAttribute('stroke-width','2');line.setAttribute('transform',`translate(0 ${y-(bottom-(Number(line.dataset.priceValue)-low)/(high-low)*(bottom-top))})`);};
    const clean=()=>{window.removeEventListener('pointermove',move);window.removeEventListener('pointerup',end);window.removeEventListener('pointercancel',cancel);line.style.opacity='';line.setAttribute('stroke','transparent');line.setAttribute('stroke-width','14');line.removeAttribute('transform');};
    const end=()=>{clean();if(moved)dispatch(line,value);};const cancel=()=>clean();
    window.addEventListener('pointermove',move,{signal});window.addEventListener('pointerup',end,{once:true,signal});window.addEventListener('pointercancel',cancel,{once:true,signal});
  },{signal});
  workspace.addEventListener('keydown',event=>{const line=(event.target as Element).closest<SVGElement>('[data-price-input]');if(!line || line.closest('[data-market-owner]')&&line.closest('[data-market-owner]')!==workspace || !['ArrowUp','ArrowDown'].includes(event.key))return;event.preventDefault();const value=Number(line.dataset.priceValue)+(event.key==='ArrowUp'?.01:-.01);dispatch(line,line.dataset.priceLeg?Math.max(.01,value):value);},{signal});
}
export function priceChart(series:Point[][],colors:string[],esc:Escape,reference:PriceReference[]=[],bars:Row[]=[],maxGap=10000,viewportWidth=700,viewportHeight=240,range?:ChartRange,barInterval?:number){
  series=series.map(set=>[...new Map(set.filter(p=>Number.isFinite(p.time)&&Number.isFinite(p.value)).map(p=>[p.time,p])).values()].sort((a,b)=>a.time-b.time));
  bars=bars.filter(b=>Number.isFinite(timestamp(b.time))&&['open','high','low','close'].every(key=>finite(b[key]))).sort((a,b)=>timestamp(a.time)-timestamp(b.time));
  const allTimes=[...series.flat().map(p=>p.time),...bars.map(b=>timestamp(b.time))];
  if(range){series=series.map(set=>set.filter(p=>p.time>=range.from&&p.time<=range.to));bars=bars.filter(b=>timestamp(b.time)>=range.from&&timestamp(b.time)<=range.to);}
  const points=series.flat(),values=[...points.map(p=>p.value),...bars.flatMap(b=>[Number(b.low),Number(b.high)]),...reference.filter(r=>finite(r.value)).map(r=>Number(r.value))];
  if(!points.length&&!bars.length&&!range)return '<div class="chart-unavailable quote-empty">暂无该序列</div>'+referenceList(reference,esc);
  const times=[...points.map(p=>p.time),...bars.map(b=>timestamp(b.time))],lo=values.length?Math.min(...values):0,hi=values.length?Math.max(...values):1,padding=Math.max((hi-lo)*.12,.01),min=lo-padding,max=hi+padding;
  if(!times.length&&!range)return '<div class="chart-unavailable quote-empty">等待行情，可通过价格编辑调整计划</div>'+referenceList(reference,esc);
  // Use the card's actual width: a fixed viewBox plus max-height letterboxes wide charts.
  const width=Math.max(220,viewportWidth),right=width-20,height=Math.max(100,viewportHeight),bottom=height-30;
  const rawEnd=Math.max(...allTimes),rawBegin=Math.min(...allTimes),pad=Math.max((rawEnd-rawBegin)*.025,1),end=range?.to??rawEnd+pad,begin=range?.from??rawBegin-pad,x=(t:number)=>54+(t-begin)/(end-begin)*(right-54),y=(v:number)=>bottom-(v-min)/(max-min)*(bottom-20);
  const grid=Array.from({length:4},(_,i)=>{const v=min+(max-min)*i/3;return `<path d="M54 ${y(v)}H${right}" stroke="#e8edf4" stroke-dasharray="2 4"/><text x="46" y="${y(v)+4}" text-anchor="end">${v.toFixed(2)}</text>`;}).join('');
  const lines=series.map((set,i)=>{let last:Point|undefined;const path=set.map(p=>{const move=!last || p.time-last.time>maxGap;last=p;return `${move?'M':'L'}${x(p.time)} ${y(p.value)}`;}).join(' ');return `<path class="quote-series" d="${path}" fill="none" stroke="${colors[i]}" stroke-width="1.7"/>`+set.map(p=>`<circle cx="${x(p.time)}" cy="${y(p.value)}" r="2" fill="${colors[i]}"><title>${esc(p.label)}</title></circle>`).join('');}).join('');
  // A single observation has no segment. Show its price across the viewport
  // without inventing a second tick or claiming a fresh quote.
  const lastQuotes=series.map((set,i)=>{const p=set.at(-1);return p?`<path class="quote-price-level" d="M54 ${y(p.value)}H${right}" stroke="${colors[i]}" stroke-dasharray="3 4" opacity=".6"><title>${esc('最后观测 · '+p.label)}</title></path>`:'';}).join('');
  const spacing=barInterval || (bars.length>1?Math.min(...bars.slice(1).map((b,i)=>timestamp(b.time)-timestamp(bars[i].time)).filter(n=>n>0)):60000);
  const candleWidth=Math.max(1,Math.min(40,(right-54)*.7*spacing/(end-begin)));
  const candles=bars.map(b=>{const color=Number(b.close)>=Number(b.open)?'#16816c':'#d45d64';return `<g class="native-candle" data-time="${esc(b.time)}"><title>${esc(et(b.time))} O ${esc(b.open)} H ${esc(b.high)} L ${esc(b.low)} C ${esc(b.close)} · 成交量 ${esc(b.volume)}</title><path d="M${x(timestamp(b.time))} ${y(Number(b.high))}V${y(Number(b.low))}" stroke="${color}"/><rect x="${x(timestamp(b.time))-candleWidth/2}" y="${Math.min(y(Number(b.open)),y(Number(b.close)))}" width="${candleWidth}" height="${Math.max(1,Math.abs(y(Number(b.open))-y(Number(b.close))))}" fill="${color}"/></g>`;}).join('');
  const visibleRefs=reference.filter(r=>finite(r.value)&&Number(r.value)>=min&&Number(r.value)<=max);
  const groups=new Map<number,PriceReference[]>();for(const r of visibleRefs){const value=Number(r.value);groups.set(value,[...(groups.get(value)||[]),r]);}
  const labels=Array.from(groups,([value,items])=>({value,items,labelY:y(value)-4})).sort((a,b)=>a.labelY-b.labelY);
  labels.forEach((label,i)=>label.labelY=Math.max(20,label.labelY,i?labels[i-1].labelY+16:20));
  for(let i=labels.length-1;i>=0;i--)labels[i].labelY=Math.min(bottom-6,labels[i].labelY,i<labels.length-1?labels[i+1].labelY-16:bottom-6);
  const short=(r:PriceReference)=>r.scope==='order'&&r.legId?(r.kind==='OPEN'?'入场定价参考':'平仓定价参考'):({average:'均价',entry:'入场',stop:'SL',take_profit:'TP',OPEN:'入场委托',CLOSE:'平仓委托'} as Record<string,string>)[r.kind||'']||r.label;
  const refs=labels.map(({value,items,labelY})=>{const r=items.find(item=>item.input)||items[0],lineY=y(value),title=items.map(item=>item.label).join(' / '),label=[...new Set(items.map(item=>(item.scope==='plan'?'计划 ':'')+short(item)))].join(' / ');
    return `<path d="M54 ${lineY}H${right}" stroke="${r.color||'#4d6cd8'}" stroke-dasharray="${r.lineStyle==='solid'?'none':'5 4'}"/>${items.filter(item=>item.input).map(item=>`<path d="M54 ${lineY}H${right}" stroke="transparent" stroke-width="14" data-price-input="${esc(item.input)}" data-price-leg="${esc(item.legId||'')}" data-price-kind="${esc(item.kind||'')}" data-price-scope="${esc(item.scope||'plan')}" data-price-group="${esc(item.groupId||'')}" data-price-value="${esc(item.value)}" role="slider" tabindex="0" aria-label="${esc(item.label)}" aria-valuenow="${esc(item.value)}" style="cursor:ns-resize;touch-action:none"/>`).join('')}${Math.abs(labelY-(lineY-4))>2?`<path d="M${right-110} ${lineY}L${right-95} ${labelY-4}" stroke="${r.color||'#4d6cd8'}" opacity=".5"/>`:''}<text data-reference-label x="${right-4}" y="${labelY}" text-anchor="end" style="fill:${r.color||'#4d6cd8'};paint-order:stroke;stroke:white;stroke-width:3px"><title>${esc(title)}</title>${esc(label)} ${esc(value)}</text>`;}).join('');
  const offscale=reference.filter(r=>finite(r.value)&&(Number(r.value)<min||Number(r.value)>max)).map(r=>`<span style="color:${r.color||'#4d6cd8'}">${Number(r.value)>max?'↑':'↓'} ${esc(r.label)} ${esc(r.value)}</span>`).join(' · ');
  const labelCount=Math.max(2,Math.min(5,Math.floor((right-54)/100)));
  const axis=Array.from({length:labelCount},(_,i)=>{const t=begin+(end-begin)*i/(labelCount-1);return `<text x="${x(t)}" y="${height-6}" text-anchor="${i===0?'start':i===labelCount-1?'end':'middle'}">${esc(axisTime(t,(end-begin)/(labelCount-1)<60000))}${i===labelCount-1?' ET':''}</text>`;}).join('');
  return `<svg class="market-plot" width="${width}" height="${height}" viewBox="0 0 ${width} ${height}" role="group" aria-label="行情价格图（价格线支持拖动及方向键）" data-time-from="${begin}" data-time-to="${end}" data-price-low="${min}" data-price-high="${max}" data-price-top="20" data-price-bottom="${bottom}">${grid}${candles}${lines}${lastQuotes}${refs}${axis}${!points.length&&!bars.length?`<text x="${width/2}" y="${height/2}" text-anchor="middle">当前窗口暂无该序列数据</text>`:""}</svg>${offscale?`<small class="chart-offscale">${offscale}</small>`:''}${referenceList(reference,esc)}`;
}
