import {bindChartWorkspace} from './workspace-charts';
import {optionLabel} from './contract-labels';
import {workspaceSpec} from './workspace-model';
import {ApiError,request,watchStream} from './api';
type Row=Record<string,any>;
type Escape=(value:unknown)=>string;
type Point={time:number,value:number,label:string};
const timestamp=(value:unknown)=>Date.parse(String(value));
const et=(value:unknown)=>Number.isFinite(timestamp(value))?new Date(String(value)).toLocaleString('zh-CN',{timeZone:'America/New_York',hour12:false}):'—';
const axisTime=(value:number,seconds=false)=>new Date(value).toLocaleTimeString('zh-CN',{timeZone:'America/New_York',hour12:false,hour:'2-digit',minute:'2-digit',...(seconds?{second:'2-digit' as const}:{})});
const finite=(value:unknown)=>value!==null && value!==undefined && Number.isFinite(Number(value));

export function marketMarkup(item:Row,esc:Escape){
  const spec=workspaceSpec(item);
  const legend=(underlying=false)=>`<div class="market-legend"><span><i style="--legend-color:#16816c"></i>原始成交 K 线</span><span><i style="--legend-color:#16816c"></i>Bid</span><span><i style="--legend-color:#c18a35"></i>Ask</span>${underlying?'<span><i style="--legend-color:#4d6cd8"></i>Last</span>':'<span class="legend-reference"><i style="--legend-color:#4d6cd8"></i>计划入场参考</span>'}</div>`;
  return `<div class="market-chart-heading"><div><h3>底层 + 全部 ${spec.legs.length} 个合约 + 同步净值</h3><p class="section-note">原始成交、实时买卖报价和组合同步参考共用时间轴。</p></div><label>图表布局<select data-chart-layout aria-label="图表布局"><option value="columns">全部双列显示</option><option value="stack">全部纵排显示</option></select></label></div><div class="market-toolbar"><label>成交 K 线 <select id="market-timeframe"><option value="1Min">1 分钟</option><option value="5Min">5 分钟</option><option value="15Min">15 分钟</option><option value="30Min">30 分钟</option></select></label><button type="button" id="market-refresh">刷新行情</button><button type="button" id="market-more" hidden>下一页成交 K 线</button><span id="market-status" role="status">进入行情区域后连接</span></div><p id="market-window" class="section-note">原始成交 K 线与实时 Bid / Ask 共用价格和时间轴；净清算参考按固定比例同步计算。</p><div class="workspace-charts"><article class="workspace-chart" id="market-underlying"><div class="card-title"><h3>${esc(spec.legs[0]?.contract.underlying ?? '底层')} 底层走势</h3><small data-underlying-quote>Bid — / Ask — / Last —</small><button type="button" class="chart-max" data-chart-expand="market-underlying" aria-label="放大底层走势图" aria-pressed="false">⛶</button></div><div data-underlying-chart><div class="chart-unavailable">原始成交 K 线与底层报价待加载</div></div>${legend(true)}<small data-underlying-quality>底层参考行情</small></article>${spec.legs.map((leg:Row,index:number)=>`<article class="workspace-chart" id="market-leg-${index}" data-market-leg="${esc(leg.contract.contract_id)}"><div class="card-title"><h3>L${index+1} · ${esc(optionLabel(leg.contract))} · ${esc(leg.contract.expiry)}</h3><small data-quote-label>Bid — / Ask —</small><button type="button" class="chart-max" data-chart-expand="market-leg-${index}" aria-label="放大 L${index+1} 合约图" aria-pressed="false">⛶</button></div><div data-leg-chart><div class="chart-unavailable">原始成交 K 线与实时 Bid / Ask 待加载</div></div>${legend()}</article>`).join('')}<article class="workspace-chart" id="market-net"><div class="card-title"><h3>组合同步净清算参考（非 K 线）</h3><strong data-net-value>—</strong><button type="button" class="chart-max" data-chart-expand="market-net" aria-label="放大组合净清算参考图" aria-pressed="false">⛶</button></div><div data-net-chart><div class="chart-unavailable">等待全部腿的同步报价</div></div><div class="market-legend"><span><i style="--legend-color:#4d6cd8"></i>净清算参考</span><span class="legend-reference"><i style="--legend-color:#4d6cd8"></i>计划入场</span><span class="legend-reference"><i style="--legend-color:#d45d64"></i>初始 SL</span><span class="legend-reference"><i style="--legend-color:#16816c"></i>TP</span></div><small data-net-quality>参考估值不代表成交或已激活保护</small></article></div>`;
}

function svg(series:Point[][],colors:string[],esc:Escape,reference:{value:unknown,label:string,color?:string}[]=[],bars:Row[]=[],maxGap=10000,viewportWidth=700){
  series=series.map(set=>[...new Map(set.filter(p=>Number.isFinite(p.time)&&Number.isFinite(p.value)).map(p=>[p.time,p])).values()].sort((a,b)=>a.time-b.time));
  bars=bars.filter(b=>Number.isFinite(timestamp(b.time))&&['open','high','low','close'].every(key=>finite(b[key]))).sort((a,b)=>timestamp(a.time)-timestamp(b.time));
  const points=series.flat(),values=[...points.map(p=>p.value),...bars.flatMap(b=>[Number(b.low),Number(b.high)])];
  if(!values.length)return '<div class="chart-unavailable quote-empty">暂无该序列</div>';
  const times=[...points.map(p=>p.time),...bars.map(b=>timestamp(b.time))],lo=Math.min(...values),hi=Math.max(...values),padding=Math.max((hi-lo)*.12,.01),min=lo-padding,max=hi+padding;
  if(!times.length)return '<div class="chart-unavailable quote-empty">等待行情</div>';
  // Use the card's actual width: a fixed viewBox plus max-height letterboxes wide charts.
  const width=Math.max(220,viewportWidth),right=width-20,height=240,bottom=height-30;
  const end=Math.max(...times),begin=Math.min(Math.min(...times),end-60000),x=(t:number)=>54+(t-begin)/(end-begin)*(right-54),y=(v:number)=>bottom-(v-min)/(max-min)*(bottom-20);
  const grid=Array.from({length:4},(_,i)=>{const v=min+(max-min)*i/3;return `<path d="M54 ${y(v)}H${right}" stroke="#e8edf4" stroke-dasharray="2 4"/><text x="46" y="${y(v)+4}" text-anchor="end">${v.toFixed(2)}</text>`;}).join('');
  const lines=series.map((set,i)=>{let last:Point|undefined;const path=set.map(p=>{const move=!last || p.time-last.time>maxGap;last=p;return `${move?'M':'L'}${x(p.time)} ${y(p.value)}`;}).join(' ');return `<path class="quote-series" d="${path}" fill="none" stroke="${colors[i]}" stroke-width="1.7"/>`+set.map(p=>`<circle cx="${x(p.time)}" cy="${y(p.value)}" r="2" fill="${colors[i]}"><title>${esc(p.label)}</title></circle>`).join('');}).join('');
  const candleWidth=Math.min(9,Math.max(2,(right-54)*.8/Math.max(bars.length,1)));
  const candles=bars.map(b=>{const color=Number(b.close)>=Number(b.open)?'#16816c':'#d45d64';return `<g class="native-candle" data-time="${esc(b.time)}"><title>${esc(et(b.time))} O ${esc(b.open)} H ${esc(b.high)} L ${esc(b.low)} C ${esc(b.close)} · 成交量 ${esc(b.volume)}</title><path d="M${x(timestamp(b.time))} ${y(Number(b.high))}V${y(Number(b.low))}" stroke="${color}"/><rect x="${x(timestamp(b.time))-candleWidth/2}" y="${Math.min(y(Number(b.open)),y(Number(b.close)))}" width="${candleWidth}" height="${Math.max(1,Math.abs(y(Number(b.open))-y(Number(b.close))))}" fill="${color}"/></g>`;}).join('');
  const refs=reference.filter(r=>finite(r.value)&&Number(r.value)>=min&&Number(r.value)<=max).map(r=>`<path d="M54 ${y(Number(r.value))}H${right}" stroke="${r.color || '#4d6cd8'}" stroke-dasharray="5 4"/><text x="${right-4}" y="${y(Number(r.value))-4}" text-anchor="end" style="fill:${r.color || '#4d6cd8'}">${esc(r.label)} ${esc(r.value)}</text>`).join('');
  const offscale=reference.filter(r=>finite(r.value)&&(Number(r.value)<min||Number(r.value)>max)).map(r=>`<span style="color:${r.color||'#4d6cd8'}">${Number(r.value)>max?'↑':'↓'} ${esc(r.label)} ${esc(r.value)}</span>`).join(' · ');
  const labelCount=Math.max(2,Math.min(5,Math.floor((right-54)/100)));
  const axis=Array.from({length:labelCount},(_,i)=>{const t=begin+(end-begin)*i/(labelCount-1);return `<text x="${x(t)}" y="${height-6}" text-anchor="${i===0?'start':i===labelCount-1?'end':'middle'}">${esc(axisTime(t,(end-begin)/(labelCount-1)<60000))}${i===labelCount-1?' ET':''}</text>`;}).join('');
  return `<svg class="market-plot" width="${width}" height="${height}" viewBox="0 0 ${width} ${height}" role="img" aria-label="行情价格图">${grid}${candles}${lines}${refs}${axis}</svg>${offscale?`<small class="chart-offscale">${offscale}</small>`:''}`;
}

export function bindMarket(workspace:HTMLElement,item:Row,signal:AbortSignal,esc:Escape){
  const pane=workspace.querySelector<HTMLElement>('#workspace-market')!,body=pane.querySelector<HTMLElement>('.workspace-pane-body')!;
  const status=pane.querySelector<HTMLElement>('#market-status')!,more=pane.querySelector<HTMLButtonElement>('#market-more')!,timeframe=pane.querySelector<HTMLSelectElement>('#market-timeframe')!;
  const base=`/baskets/${encodeURIComponent(item.basket_id)}/market`,spec=workspaceSpec(item);
  const draftMode=!item.plan?.spec || !!item.draft && item.draft.spec.plan_version!==item.plan?.version;
  const marketContext=draftMode?new URLSearchParams({draft_version:String(item.resource_version)}):new URLSearchParams({plan_id:String(item.plan.plan_id)});
  let dialogVisible=false;
  let visible=false,summaryVisible=false,positionVisible=false,pricesVisible=false,legsVisible=false,controller:AbortController|undefined,loaded=false,cursor:string|null=null,busy=false;
  let bars:Row[]=[],net:Point[]=[],ticks=new Map<string,[Point[],Point[]]>(),historyTask:Promise<void>|undefined;
  let underlyingTicks:Point[][]=[[],[],[]],underlyingBars:Row[]=[];
  let historyWindow: {from:string,to:string}|undefined;
  const underlyingHost=pane.querySelector('#market-underlying')!;
  const summary=workspace.querySelector<HTMLElement>('[data-underlying-summary]')!,summaryTime=workspace.querySelector<HTMLElement>('[data-underlying-summary-time]')!;
  const chartVisible=()=>dialogVisible || visible && !pane.hidden && !pane.classList.contains('pane-collapsed');
  const legsPane=workspace.querySelector<HTMLElement>('#workspace-legs')!;
  const legsChartVisible=()=>legsVisible && !!legsPane && !legsPane.hidden && !legsPane.classList.contains('pane-collapsed');
  const eligible=()=>(chartVisible() || legsChartVisible() || summaryVisible || positionVisible || pricesVisible) && !document.hidden && !signal.aborted;
  const invalidate=(message:string)=>{
    workspace.querySelectorAll<HTMLElement>('[data-draft-quote]').forEach(field=>field.textContent='—');
    workspace.querySelectorAll<HTMLElement>('[data-draft-live-leg]').forEach(field=>field.textContent='报价未实时观察；已保存 A / B 参考保持不变');
    workspace.dispatchEvent(new CustomEvent('workspace-observation',{detail:{error:message}}));status.textContent=message;summary.textContent='— / — / —';summaryTime.textContent='底层报价未实时观察';underlyingHost.querySelector('[data-underlying-quote]')!.textContent='未实时观察 · Bid — / Ask — / Last —';underlyingHost.querySelector('[data-underlying-quality]')!.textContent='连接未实时观察；图中保留历史参考';pane.querySelector('[data-net-value]')!.textContent='—';pane.querySelector('[data-net-quality]')!.textContent='连接未实时观察；图中保留已接收的参考序列';workspace.querySelectorAll<HTMLElement>('[data-quote-label]').forEach(label=>{if(!label.textContent!.startsWith('未实时观察'))label.textContent='未实时观察 · '+label.textContent;});};
  const stop=()=>{controller?.abort();controller=undefined;invalidate('行情连接已暂停');};
  const point=(quote:Row,key:string):Point=>({time:timestamp(quote.as_of),value:Number(quote[key]),label:`${et(quote.as_of)} ET ${key==='bid'?'Bid':'Ask'} ${quote[key]}`});
  const paintBars=()=>workspace.querySelectorAll<HTMLElement>('[data-market-leg]').forEach(host=>{
    const values=bars.filter(bar=>bar.canonical_id===host.dataset.marketLeg).sort((a,b)=>timestamp(a.time)-timestamp(b.time));
    const leg=spec.legs.find((value:Row)=>value.contract.contract_id===host.dataset.marketLeg);
    const reference=item.plan_reference_snapshot?.legs?.find((value:Row)=>value.leg_id===leg.leg_id);
    const chart=host.querySelector<HTMLElement>('[data-leg-chart]')!;
    chart.innerHTML=svg(ticks.get(host.dataset.marketLeg!) || [],['#16816c','#c18a35'],esc,[{value:reference?.entry_reference_price,label:'计划入场参考'}],values,spec.entry_policy.max_quote_age_ms,chart.clientWidth);
    if(loaded && !cursor && !values.length)chart.insertAdjacentHTML('beforeend','<p class="section-note" role="status">该时段暂无交易数据</p>');
  });
  const paintUnderlying=()=>{const chart=underlyingHost.querySelector<HTMLElement>('[data-underlying-chart]')!;chart.innerHTML=svg(underlyingTicks,['#16816c','#c18a35','#4d6cd8'],esc,[],underlyingBars,spec.entry_policy.max_quote_age_ms,chart.clientWidth);};
  const paintNet=()=>{const chart=pane.querySelector<HTMLElement>('[data-net-chart]')!;
    if(net.length)chart.innerHTML=svg([net],['#4d6cd8'],esc,[{value:spec.order_policy.entry_signed_limit,label:'计划入场'},{value:spec.exit_policy.initial_stop_value,label:'初始 SL',color:'#d45d64'},{value:spec.exit_policy.take_profit_value,label:'TP',color:'#16816c'}],[],spec.entry_policy.max_quote_age_ms,chart.clientWidth);
  };
  const chartWidths=new WeakMap<Element,number>();
  let drawFrame:number|undefined;
  const draw=()=>{if(drawFrame!==undefined || signal.aborted)return;drawFrame=requestAnimationFrame(()=>{
    drawFrame=undefined;if(signal.aborted)return;paintBars();paintUnderlying();paintNet();
  });};
  const resize=new ResizeObserver(entries=>{
    let changed=false;
    for(const entry of entries){const width=Math.round(entry.contentRect.width),old=chartWidths.get(entry.target);chartWidths.set(entry.target,width);if(width>0 && (old===undefined || Math.abs(width-old)>1))changed=true;}
    if(!changed)return;
    draw();
  });
  workspace.querySelectorAll('.workspace-chart').forEach(chart=>resize.observe(chart));
  async function history(morePages:boolean,current:AbortController){
    if(busy)return;busy=true;more.disabled=true;
    try{const query=new URLSearchParams(marketContext);query.set('timeframe',timeframe.value);query.set('limit','200');if(morePages && cursor){query.set('cursor',cursor);if(historyWindow){query.set('time_from',historyWindow.from);query.set('time_to',historyWindow.to);}}
      const page=await request<Row>(base+'/history?'+query,current.signal);if(current.signal.aborted)return;
      historyWindow={from:page.time_from,to:page.time_to};
      const collected=morePages?[...bars,...page.bars]:page.bars;
      bars=[...new Map(collected.map((bar:Row)=>[bar.canonical_id+'|'+bar.time,bar])).values()] as Row[];
      cursor=page.next_cursor;loaded=true;more.hidden=!cursor;
      pane.querySelector('#market-window')!.textContent=`${et(page.time_from)} — ${et(page.time_to)} ET · ${page.coverage==='COMPLETE'?'覆盖完整':page.coverage==='PARTIAL'?'部分覆盖':'暂无覆盖'}${page.acquisition_complete?' · 本窗口已读完':''}`;
      paintBars();
      if(!morePages){const underlying=page.underlying;
        underlyingBars=underlying?.bars || [];paintUnderlying();
        if(!underlying)underlyingHost.querySelector('[data-underlying-quality]')!.textContent=page.underlying_error?.message || '暂无底层成交数据';
      }
    }catch(error){if(!current.signal.aborted)status.textContent=error instanceof Error?error.message:'行情读取失败';}
    finally{busy=false;more.disabled=false;}
  }
  function frame(value:Row,type:string){
    if(type==='market_error')throw new Error(value.message || '行情连接已断开');
    if(type!=='market_quote' || (draftMode?value.draft_version!==item.resource_version:value.plan_id!==item.plan.plan_id))return;
    workspace.dispatchEvent(new CustomEvent('workspace-observation',{detail:value}));
    status.textContent=`更新 ${et(value.observed_at)} ET`;
    const underlying=value.underlying_quote;
    if(underlying){
      const label=`Bid ${underlying.bid ?? '—'} / Ask ${underlying.ask ?? '—'} / Last ${underlying.last ?? '—'}`;
      underlyingHost.querySelector('[data-underlying-quote]')!.textContent=label;
      underlyingHost.querySelector('[data-underlying-quality]')!.textContent=`${et(underlying.as_of)} ET · 参考行情`;
      summary.textContent=`${underlying.bid ?? '—'} / ${underlying.ask ?? '—'} / ${underlying.last ?? '—'}`;
      summaryTime.textContent=et(underlying.as_of)+' ET';
      ['bid','ask','last'].forEach((key,index)=>{const series=underlyingTicks[index];if(finite(underlying[key]) && timestamp(underlying.as_of)>(series.at(-1)?.time ?? 0)){series.push({time:timestamp(underlying.as_of),value:Number(underlying[key]),label:`${et(underlying.as_of)} ET ${key} ${underlying[key]}`});if(series.length>300)series.shift();}});
      draw();
    }else{
      summary.textContent='— / — / —';summaryTime.textContent='底层报价 '+(value.underlying_status || 'WAITING');
      underlyingHost.querySelector('[data-underlying-quote]')!.textContent='Bid — / Ask — / Last —';
      underlyingHost.querySelector('[data-underlying-quality]')!.textContent='底层报价 '+(value.underlying_status || 'WAITING');
    }
    for(const quote of value.quotes){const priceCard=Array.from(workspace.querySelectorAll<HTMLElement>('[data-draft-live-leg]')).find(el=>el.dataset.draftLiveLeg===quote.contract_id);if(priceCard){
      const card=priceCard.closest('[data-leg]')!,fresh=timestamp(value.observed_at)-timestamp(quote.as_of)<=spec.entry_policy.max_quote_age_ms;
      card.querySelector('[data-draft-mid-label]')!.textContent=fresh?'当前 Mid':'快照 Mid';
      for(const [key,amount] of Object.entries({bid:quote.bid,ask:quote.ask,mid:finite(quote.bid)&&finite(quote.ask)?((Number(quote.bid)+Number(quote.ask))/2).toFixed(2):null}))card.querySelector(`[data-draft-quote="${key}"]`)!.textContent=amount==null?'—':String(amount);
      priceCard.textContent=`${fresh?'当前报价':'历史快照'} · ${et(quote.as_of)} ET · ${quote.quality}`;
    }const host=Array.from(workspace.querySelectorAll<HTMLElement>('[data-market-leg]')).find(el=>el.dataset.marketLeg===quote.contract_id);if(!host)continue;
      host.querySelector('[data-quote-label]')!.textContent=`Bid ${quote.bid ?? '—'} / Ask ${quote.ask ?? '—'} · ${timestamp(value.observed_at)-timestamp(quote.as_of)>spec.entry_policy.max_quote_age_ms?'STALE':quote.quality}`;
      const series=ticks.get(quote.contract_id) || [[],[]];
      ['bid','ask'].forEach((key,index)=>{if(finite(quote[key]) && timestamp(quote.as_of)> (series[index].at(-1)?.time ?? 0)){series[index].push(point(quote,key));if(series[index].length>300)series[index].shift();}});
      ticks.set(quote.contract_id,series);
    }
    draw();
    const netHost=pane.querySelector('#market-net')!;
    netHost.querySelector('[data-net-value]')!.textContent=value.net_liquidation ?? '—';
    netHost.querySelector('[data-net-quality]')!.textContent=value.net_liquidation===null?`估值不可用 · ${value.quality_reasons.join(' / ')}`:`报价 ${et(value.quote_as_of)} ET · ${value.warnings.join(' / ') || '同步参考估值'}`;
    if(finite(value.net_liquidation) && timestamp(value.quote_as_of)>(net.at(-1)?.time ?? 0)){net.push({time:timestamp(value.quote_as_of),value:Number(value.net_liquidation),label:`${et(value.quote_as_of)} ET 净清算参考 ${value.net_liquidation}`});if(net.length>300)net.shift();}
    draw();
  }
  function start(){
    if(!eligible() || controller)return;const current=controller=new AbortController();status.textContent='连接行情…';
    // Completed facts do not depend on a still-tradable option quote stream.
    // Read once for the visible workspace before opening its live connection.
    void (async()=>{
      try{if(!draftMode){const facts=await request<Row>(`/baskets/${encodeURIComponent(item.basket_id)}/workspace?`+new URLSearchParams({plan_id:item.plan.plan_id}),current.signal);
        if(!current.signal.aborted)workspace.dispatchEvent(new CustomEvent('workspace-observation',{detail:{workspace:facts}}));}
      }catch(error){if(!current.signal.aborted)workspace.dispatchEvent(new CustomEvent('workspace-observation',{detail:{workspace_error:{message:error instanceof Error?error.message:'本轮事实暂时无法读取'}}}));}
      if(current.signal.aborted)return;
      if((chartVisible() || legsChartVisible()) && !loaded)historyTask=(async()=>{await historyTask;if(!current.signal.aborted && !loaded)await history(false,current);})();
      let failures=0;
      while(!current.signal.aborted && eligible()){
        try{await watchStream(base+'/events?'+new URLSearchParams(marketContext),current.signal,(value,type)=>{if(type==='market_quote')failures=0;frame(value,type);});
          if(!current.signal.aborted)invalidate('行情连接已结束，正在恢复推送');}
        catch(error){if(current.signal.aborted)break;invalidate(error instanceof Error?error.message:'行情连接已断开');
          if(error instanceof ApiError && [401,403,409,422].includes(error.status))break;}
        if(current.signal.aborted || !eligible())break;
        await new Promise<void>(resolve=>{const done=()=>{clearTimeout(timer);current.signal.removeEventListener('abort',done);resolve();};
          const timer=setTimeout(done,Math.min(8000,1000*2**Math.min(failures++,3)));
          current.signal.addEventListener('abort',done,{once:true});});
      }
    })();
  }
  const sync=()=>{if(!eligible()){stop();return;}start();
    if((chartVisible() || legsChartVisible()) && !loaded && !busy && controller){const current=controller;historyTask=(async()=>{await historyTask;if(!current.signal.aborted && !loaded)await history(false,current);})();}
  };
  bindChartWorkspace(workspace,item,signal,open=>{dialogVisible=open;sync();});
  const overview=workspace.querySelector('.workspace-overview')!,position=workspace.querySelector('#workspace-position')!,prices=workspace.querySelector('#workspace-plan')!;
  const observer=new IntersectionObserver(entries=>{for(const entry of entries){if(entry.target===body)visible=entry.isIntersecting;else if(entry.target===overview)summaryVisible=entry.isIntersecting;else if(entry.target===prices)pricesVisible=entry.isIntersecting;else if(entry.target===legsPane?.querySelector('.workspace-pane-body'))legsVisible=entry.isIntersecting;else positionVisible=entry.isIntersecting;}sync();});
  observer.observe(body);observer.observe(overview);if(draftMode && prices)observer.observe(prices);if(position)observer.observe(position.querySelector('.workspace-pane-body')!);if(legsPane)observer.observe(legsPane.querySelector('.workspace-pane-body')!);
  const mutation=new MutationObserver(sync);mutation.observe(pane,{attributes:true,attributeFilter:['class','hidden']});if(position)mutation.observe(position,{attributes:true,attributeFilter:['class','hidden']});if(legsPane)mutation.observe(legsPane,{attributes:true,attributeFilter:['class','hidden']});
  document.addEventListener('visibilitychange',sync,{signal});
  pane.querySelector('#market-refresh')!.addEventListener('click',()=>{stop();loaded=false;bars=[];net=[];ticks.clear();underlyingTicks=[[],[],[]];underlyingBars=[];paintBars();paintUnderlying();start();},{signal});
  timeframe.addEventListener('change',()=>{stop();loaded=false;bars=[];underlyingBars=[];paintBars();paintUnderlying();start();},{signal});
  more.addEventListener('click',()=>{if(controller && eligible() && cursor)void history(true,controller);},{signal});
  signal.addEventListener('abort',()=>{stop();observer.disconnect();mutation.disconnect();resize.disconnect();if(drawFrame!==undefined)cancelAnimationFrame(drawFrame);},{once:true});
}
