import {aggregateQuotes,commonRange,intervalMs,zoomRange,type ChartRange} from './chart-viewport';
import {optionLegIcons} from './option-leg-icons';
import {priceChart as svg,bindReferenceDrag,chartReferences,actualChartReferences,composeChartReferences} from './workspace-chart-prices';
import {bindChartWorkspace} from './workspace-charts';
import {bindPriceEditor} from './workspace-price-editor';
import {optionLabel} from './contract-labels';
import {workspaceSpec} from './workspace-model';
import {ApiError,StreamTransportError,request,watchStream} from './api';
type Row=Record<string,any>;
type Escape=(value:unknown)=>string;
type Point={time:number,value:number,label:string};
const timestamp=(value:unknown)=>Date.parse(String(value));
const et=(value:unknown)=>Number.isFinite(timestamp(value))?new Date(String(value)).toLocaleString('zh-CN',{timeZone:'America/New_York',hour12:false}):'—';
const finite=(value:unknown)=>value!==null && value!==undefined && String(value).trim()!=='' && Number.isFinite(Number(value));
const marketError=(error:unknown)=>error instanceof ApiError && error.code==='EXECUTION_TARGET_CHANGED'?'当前券商账户与本组合绑定不一致，请核对账户与 Adapter；已保存的价格保持不变。':error instanceof Error?error.message:'行情连接已断开';

export function marketMarkup(item:Row,esc:Escape){
  const spec=workspaceSpec(item);
  const legend=(underlying=false)=>`<div class="market-legend"><span><i style="--legend-color:#16816c"></i>原始成交 K 线</span><span><i style="--legend-color:#16816c"></i>Bid</span><span><i style="--legend-color:#c18a35"></i>Ask</span>${underlying?'<span><i style="--legend-color:#4d6cd8"></i>Last</span>':'<span class="legend-reference"><i style="--legend-color:#4d6cd8"></i>计划入场参考</span><span><i style="--legend-color:#d45d64"></i>初始 SL</span><span><i style="--legend-color:#16816c"></i>TP 参考</span>'}</div>`;
  return `<div class="market-chart-heading"><div><h3>底层 + 全部 ${spec.legs.length} 个合约 + 同步净值${optionLegIcons(spec.legs)}</h3><p class="section-note">原始成交、实时买卖报价和组合同步参考共用时间轴。</p></div><label>图表布局<select data-chart-layout aria-label="图表布局"><option value="columns">全部双列显示</option><option value="stack">全部纵排显示</option></select></label></div><div class="market-toolbar"><label>全部图表周期 <select id="market-timeframe" aria-label="全部图表周期"><option value="1Min">1 分钟</option><option value="5Min">5 分钟</option><option value="tick">Tick</option></select></label><label>纽约历史日期<input type="date" id="market-history-date" aria-label="纽约历史日期"></label><label data-plan-reference-toggle hidden><input type="checkbox" data-show-plan-references>显示计划参考</label><button type="button" data-chart-reset>重置全部缩放</button><span>滚轮同步缩放 · 默认显示共同已观察区间；分钟报价取每桶最后观测，不合成成交 K 线</span><button type="button" id="market-refresh">刷新行情</button><button type="button" id="market-more" hidden>下一页成交 K 线</button><span id="market-status" role="status">正在订阅底层与全部期权腿</span></div><p id="market-window" class="section-note">原始成交 K 线与实时 Bid / Ask 共用价格和时间轴；净清算参考按固定比例同步计算。</p><div class="workspace-charts"><article class="workspace-chart" id="market-underlying"><div class="card-title"><h3><button type="button" class="chart-title-link" data-open-chart="market-underlying">${esc(spec.legs[0]?.contract.underlying ?? '底层')} 底层走势</button></h3><small data-underlying-quote>Bid — / Ask — / Last —</small><button type="button" class="chart-max" data-chart-expand="market-underlying" aria-label="放大底层走势图" aria-pressed="false">⛶</button></div><div data-underlying-chart><div class="chart-unavailable">原始成交 K 线与底层报价待加载</div></div>${legend(true)}<small data-underlying-quality>底层参考行情</small></article>${spec.legs.map((leg:Row,index:number)=>`<article class="workspace-chart" id="market-leg-${index}" data-market-leg="${esc(leg.contract.contract_id)}"><div class="card-title"><h3><button type="button" class="chart-title-link" data-open-contract="${esc(leg.contract.contract_id)}">L${index+1} · ${esc(optionLabel(leg.contract))} · ${esc(leg.contract.expiry)}</button></h3><small data-quote-label>Bid — / Ask —</small><button type="button" class="chart-max" data-chart-expand="market-leg-${index}" aria-label="放大 L${index+1} 合约图" aria-pressed="false">⛶</button></div><div data-leg-chart><div class="chart-unavailable">原始成交 K 线与实时 Bid / Ask 待加载</div></div>${legend()}</article>`).join('')}<article class="workspace-chart" id="market-net"><div class="card-title"><h3>组合同步净清算参考（非 K 线）${optionLegIcons(spec.legs)}</h3><strong data-net-value>—</strong><button type="button" class="chart-max" data-chart-expand="market-net" aria-label="放大组合净清算参考图" aria-pressed="false">⛶</button></div><div data-net-chart><div class="chart-unavailable">等待全部腿的同步报价</div></div><div class="market-legend"><span><i style="--legend-color:#4d6cd8"></i>净清算参考</span><span class="legend-reference"><i style="--legend-color:#4d6cd8"></i>计划入场</span><span class="legend-reference"><i style="--legend-color:#d45d64"></i>初始 SL</span><span class="legend-reference"><i style="--legend-color:#16816c"></i>TP</span></div><small data-net-quality>参考估值不代表成交或已激活保护</small><p class="section-note" data-net-history-note>组合净价仅显示本会话收到的同步报价，不提供历史净值；点少或断线处不补造数据。历史走势请切换到底层或逐腿 K 线。</p></article></div>`;
}


export function bindMarket(workspace:HTMLElement,item:Row,signal:AbortSignal,esc:Escape){
  workspace.dataset.marketOwner=String(item.basket_id);
  const ownAll=<T extends Element=HTMLElement>(selector:string)=>Array.from(workspace.querySelectorAll<T>(selector)).filter(node=>node.closest('[data-market-owner]')===workspace);
  const own=<T extends Element=HTMLElement>(selector:string)=>ownAll<T>(selector)[0]??null;
  const pane=own<HTMLElement>('#workspace-market')!,body=pane.querySelector<HTMLElement>('.workspace-pane-body')!;
  const status=pane.querySelector<HTMLElement>('#market-status')!,more=pane.querySelector<HTMLButtonElement>('#market-more')!,timeframe=pane.querySelector<HTMLSelectElement>('#market-timeframe')!;
  const historyDate=pane.querySelector<HTMLInputElement>('#market-history-date')!;
  const base=`/baskets/${encodeURIComponent(item.basket_id)}/market`,spec=workspaceSpec(item);
  const draftMode=!item.plan?.spec || !!item.draft && item.draft.spec.plan_version!==item.plan?.version;
  const marketContext=draftMode?new URLSearchParams({draft_version:String(item.resource_version)}):new URLSearchParams({plan_id:String(item.plan.plan_id)});
  let dialogVisible=false,workspaceSnapshot:Row|null=null,protectionObserved=false;
  let visible=false,legsVisible=false,blocked=false,controller:AbortController|undefined,loaded=false,cursor:string|null=null,busy=false;
  let bars:Row[]=[],net:Point[]=[],ticks=new Map<string,[Point[],Point[]]>(),historyController:AbortController|undefined;
  let underlyingTicks:Point[][]=[[],[],[]],underlyingBars:Row[]=[];
  let historyWindow: {from:string,to:string}|undefined;
  let lastUnderlying:Row|null=null;
  const prices=bindPriceEditor(workspace,item,signal,esc);
  const showPlans=own<HTMLInputElement>('[data-show-plan-references]');
  const activeRound=()=>workspaceSnapshot?!!workspaceSnapshot.round_id&&workspaceSnapshot.stage!=='archive'&&!['CANCELED','BLOCKED'].includes(workspaceSnapshot.round_state):item.status==='RUNNING';
  const chartRefs=(kind:'leg'|'net',legId?:string)=>{const active=activeRound(),compare=!!showPlans?.checked;
    const toggle=own<HTMLElement>('[data-plan-reference-toggle]');if(toggle)toggle.hidden=!active;
    ownAll<HTMLElement>('.legend-reference').forEach(label=>label.hidden=active&&!compare);
    const references=composeChartReferences(chartReferences(workspace,spec,item,legId),actualChartReferences(workspaceSnapshot,kind,protectionObserved,legId),prices.references(legId),active,compare);
    // A one-leg net price has an exact contract equivalent; never allocate a
    // multi-leg net limit arbitrarily or attach net-edit handles to leg values.
    if(kind==='leg' && spec.legs.length===1 && Number.isFinite(spec.legs[0].ratio) && spec.legs[0].ratio!==0){
      const netRefs=composeChartReferences(chartReferences(workspace,spec,item),actualChartReferences(workspaceSnapshot,'net',protectionObserved),prices.references(),active,compare);
      for(const ref of netRefs){if(finite(ref.value) && !references.some(r=>finite(r.value)&&r.kind===ref.kind&&r.scope===ref.scope))references.push({...ref,value:Number(ref.value)/spec.legs[0].ratio,legId,input:undefined,label:ref.label+'（单腿折算）'});}
    }
    return references;
  };
  const underlyingHost=pane.querySelector('#market-underlying')!;
  const summary=own<HTMLElement>('[data-underlying-summary]')!,summaryTime=own<HTMLElement>('[data-underlying-summary-time]')!;
  const chartVisible=()=>dialogVisible || visible && !pane.hidden && !pane.classList.contains('pane-collapsed');
  const legsPane=own<HTMLElement>('#workspace-legs')!;
  const legsChartVisible=()=>legsVisible && !!legsPane && !legsPane.hidden && !legsPane.classList.contains('pane-collapsed');
  // Only a displayed trading desk or an explicitly opened chart consumes
  // live quotes. Preparation/records/editing never acquire a default lease.
  const viewOwner=workspace.closest<HTMLElement>('[data-workspace-view]')||workspace;
  const settings=viewOwner.querySelector<HTMLDialogElement>('#trade-settings');
  const wantsQuotes=()=>dialogVisible||viewOwner.dataset.workspaceView==='trade';
  const eligible=()=>wantsQuotes()&&!document.hidden&&!signal.aborted&&(!settings?.open||dialogVisible);
  const connectionState=(state:string,message:string)=>{status.dataset.state=state;pane.dataset.marketState=state;status.textContent=message;};
  const invalidate=(message:string,state='stale')=>{
    ownAll<HTMLElement>('[data-draft-quote]').forEach(field=>field.dataset.stale='true');
    ownAll<HTMLElement>('[data-draft-live-leg]').forEach(field=>{field.textContent='报价已过期 · '+(field.dataset.observedAt || '尚未收到首帧');});
    workspace.dispatchEvent(new CustomEvent('workspace-observation',{detail:{error:message}}));
    connectionState(state,message);summary.dataset.stale='true';
    summaryTime.textContent=lastUnderlying?`${et(lastUnderlying.as_of)} ET · 已过期`:'尚未收到底层报价';
    underlyingHost.querySelector('[data-underlying-quality]')!.textContent='连接未实时观察；保留最后快照与历史参考';
    own<HTMLElement>('[data-net-value]')!.dataset.stale='true';
    own('[data-net-quality]')!.textContent='报价已过期 · 保留最后已接收的参考估值';
    ownAll<HTMLElement>('[data-quote-label]').forEach(label=>{label.dataset.stale='true';if(!label.textContent!.startsWith('已过期'))label.textContent='已过期 · '+label.textContent;});
  };
  const stop=()=>{if(!controller)return;controller.abort();controller=undefined;invalidate('行情订阅已释放；显示行情视图时按需连接','paused');};
  const point=(quote:Row,key:string):Point=>({time:timestamp(quote.as_of),value:Number(quote[key]),label:`${et(quote.as_of)} ET ${key==='bid'?'Bid':'Ask'} ${quote[key]}`});
  const chartHeight=(chart:HTMLElement)=>chart.closest<HTMLElement>('.workspace-market-board')?.dataset.layout==='four'?125:240;
  let viewport:ChartRange|undefined,currentRange:ChartRange|undefined;
  const interval=()=>intervalMs(timeframe.value);
  const quoteSeries=(sets:Point[][])=>historyDate.value?[]:sets.map(set=>aggregateQuotes(set,interval()));
  const candles=(values:Row[])=>timeframe.value==='tick'?[]:values;
  const computeRange=()=>{
    const times=(sets:Point[][],values:Row[])=>[...quoteSeries(sets).flat().map(p=>p.time),...candles(values).map(b=>timestamp(b.time))];
    const groups=[times(underlyingTicks,underlyingBars),...spec.legs.map((leg:Row)=>times(ticks.get(leg.contract.contract_id)||[],bars.filter(b=>b.canonical_id===leg.contract.contract_id))),times([net],[])];
    currentRange=viewport||commonRange(groups,interval());
  };
  const render=(chart:HTMLElement,html:string)=>{if(chart.innerHTML!==html)chart.innerHTML=html;};
  const paintBars=()=>ownAll<HTMLElement>('[data-market-leg]').forEach(host=>{
    const values=bars.filter(bar=>bar.canonical_id===host.dataset.marketLeg).sort((a,b)=>timestamp(a.time)-timestamp(b.time));
    const leg=spec.legs.find((value:Row)=>value.contract.contract_id===host.dataset.marketLeg);
    const references=chartRefs('leg',leg.leg_id);
    const chart=host.querySelector<HTMLElement>('[data-leg-chart]')!;
    render(chart,svg(quoteSeries(ticks.get(host.dataset.marketLeg!) || []),['#16816c','#c18a35'],esc,references,candles(values),Math.max(spec.entry_policy.max_quote_age_ms,interval()*1.5),chart.clientWidth,chartHeight(chart),currentRange,interval()));
    if(loaded && !cursor && !values.length)chart.insertAdjacentHTML('beforeend','<p class="section-note" role="status">该时段暂无交易数据</p>');
  });
  const paintUnderlying=()=>{const chart=underlyingHost.querySelector<HTMLElement>('[data-underlying-chart]')!;
    const trigger=own<HTMLSelectElement>('[name="spot-trigger"]')?.value,opinion=own<HTMLInputElement>('#enable-opinion')?.checked;
    const value=(name:string)=>own<HTMLInputElement>(`[name="${name}"]`)?.value;
    const planRefs=[{value:trigger && trigger!=='none'?value('scenario.entry_spot'):null,label:'计划标的触发价'},{value:opinion?value('scenario.target_spot'):null,label:'用户目标假设',color:'#16816c'},{value:opinion?value('scenario.stop_spot'):null,label:'用户压力假设',color:'#d45d64'}];
    const references=[...(!activeRound()||showPlans?.checked?planRefs:[]),...actualChartReferences(workspaceSnapshot,'underlying',protectionObserved)];
    render(chart,svg(quoteSeries(underlyingTicks),['#16816c','#c18a35','#4d6cd8'],esc,references,candles(underlyingBars),Math.max(spec.entry_policy.max_quote_age_ms,interval()*1.5),chart.clientWidth,chartHeight(chart),currentRange,interval()));};
  const paintNet=()=>{const chart=own<HTMLElement>('[data-net-chart]')!;
    render(chart,svg(quoteSeries([net]),['#4d6cd8'],esc,chartRefs('net'),[],Math.max(spec.entry_policy.max_quote_age_ms,interval()*1.5),chart.clientWidth,chartHeight(chart),currentRange,interval()));
  };
  workspace.addEventListener('wheel',event=>{
    const plot=(event.target as Element).closest<SVGElement>('svg.market-plot');
    if(!plot||plot.closest('[data-market-owner]')!==workspace||!currentRange||!event.deltaY)return;
    event.preventDefault();const rect=plot.getBoundingClientRect(),width=Number(plot.getAttribute('width'));
    const local=rect.width?(event.clientX-rect.left)/rect.width*width:width/2;
    viewport=zoomRange(currentRange,Math.exp(Math.max(-1,Math.min(1,event.deltaY*.002))),(local-54)/(width-74),Math.max(1,interval()*.5));draw();
  },{signal,passive:false});
  own('[data-chart-reset]')?.addEventListener('click',()=>{viewport=undefined;draw();},{signal});
  showPlans?.addEventListener('change',()=>draw(),{signal});
  const chartWidths=new WeakMap<Element,string>();
  let drawFrame:number|undefined;
  const draw=()=>{if(drawFrame!==undefined || signal.aborted)return;drawFrame=requestAnimationFrame(()=>{
    drawFrame=undefined;if(signal.aborted)return;computeRange();paintBars();paintUnderlying();paintNet();
  });};
  const resize=new ResizeObserver(entries=>{
    let changed=false;
    for(const entry of entries){const width=Math.round(entry.contentRect.width),size=width+'|'+Math.round(entry.contentRect.height),old=chartWidths.get(entry.target);chartWidths.set(entry.target,size);if(width>0&&old!==size)changed=true;}
    if(!changed)return;
    draw();
  });
  ownAll('.workspace-chart').forEach(chart=>resize.observe(chart));
  bindReferenceDrag(workspace,signal);
  workspace.addEventListener('workspace-reference-changed',draw,{signal});
  workspace.addEventListener('workspace-observation',event=>{const detail=(event as CustomEvent<Row>).detail;if(detail.workspace){workspaceSnapshot=detail.workspace;protectionObserved=true;}else if(detail.error || detail.workspace_error)protectionObserved=false;draw();},{signal});
  for(const type of ['input','change'])workspace.addEventListener(type,event=>{const target=event.target as HTMLInputElement;if(target.name?.startsWith('scenario.') || target.name==='spot-trigger' || target.id==='enable-opinion')draw();},{signal});
  async function history(morePages:boolean){
    if(busy)return;busy=true;more.disabled=true;
    const current=historyController=new AbortController();
    try{const query=new URLSearchParams(marketContext);query.set('timeframe',timeframe.value==='tick'?'1Min':timeframe.value);query.set('limit','200');if(historyDate.value && !morePages)query.set('history_date',historyDate.value);if(morePages && cursor){query.set('cursor',cursor);if(historyWindow){query.set('time_from',historyWindow.from);query.set('time_to',historyWindow.to);}}
      const page=await request<Row>(base+'/history?'+query,current.signal);if(current.signal.aborted)return;
      historyWindow={from:page.time_from,to:page.time_to};
      const collected=morePages?[...bars,...page.bars]:page.bars;
      bars=[...new Map(collected.map((bar:Row)=>[bar.canonical_id+'|'+bar.time,bar])).values()] as Row[];
      cursor=page.next_cursor;loaded=true;more.hidden=!cursor;
      pane.dispatchEvent(new CustomEvent('market-history-ready',{bubbles:true,detail:{contracts:[...new Set(bars.filter(bar=>finite(bar.close)&&Number.isFinite(timestamp(bar.time))).map(bar=>bar.canonical_id))],underlying:(page.underlying?.bars??underlyingBars).length>0}}));
      pane.querySelector('#market-window')!.textContent=`${et(page.time_from)} — ${et(page.time_to)} ET · ${page.coverage==='COMPLETE'?'覆盖完整':page.coverage==='PARTIAL'?'部分覆盖':'暂无期权覆盖'}${page.acquisition_complete?' · 本窗口已读完':''}${page.option_error?' · 期权历史不可用（'+page.option_error.code+'），标的 K 线独立读取':''}`;
      draw();
      if(!morePages){const underlying=page.underlying;
        underlyingBars=underlying?.bars || [];draw();
        if(!underlying)underlyingHost.querySelector('[data-underlying-quality]')!.textContent=page.underlying_error?.message || '暂无底层成交数据';
      }
    }catch(error){if(!current.signal.aborted){pane.querySelector('#market-window')!.textContent='历史 K 线读取失败 · '+marketError(error);pane.dispatchEvent(new CustomEvent('market-history-ready',{bubbles:true,detail:{contracts:[],underlying:false,failed:true}}));}}
    finally{if(historyController===current){historyController=undefined;busy=false;more.disabled=false;}}
  }
  function frame(value:Row,type:string){
    if(type==='market_error'){
      if(value.retryable===true || value.code==='OPTION_STREAM_ENDED')throw new StreamTransportError(value.message||'行情推送连接已结束。');
      throw new ApiError(value.code||'MARKET_STREAM_UNAVAILABLE',value.message || '行情暂不可用，请核对当前状态。',['EXECUTION_TARGET_CHANGED','CHART_PLAN_CHANGED','CHART_DRAFT_CHANGED','OPTION_CONTEXT_REQUIRED'].includes(value.code)?409:503);
    }
    if(type!=='market_quote' || (draftMode?value.draft_version!==item.resource_version:value.plan_id!==item.plan.plan_id))return;
    workspace.dispatchEvent(new CustomEvent('workspace-observation',{detail:value}));
    const freshQuotes=value.quotes.filter((quote:Row)=>{const age=timestamp(value.observed_at)-timestamp(quote.as_of);return age>=0 && age<=spec.entry_policy.max_quote_age_ms;}).length;
    connectionState(freshQuotes===spec.legs.length?'live':freshQuotes?'waiting':value.quotes.length?'stale':'waiting',`已连接 · ${freshQuotes}/${spec.legs.length} 腿报价有效 · ${et(value.observed_at)} ET${freshQuotes<spec.legs.length?' · 等待新报价':''}`);
    const underlying=value.underlying_quote || value.underlying_snapshot || lastUnderlying;
    const underlyingFresh=!!value.underlying_quote;
    if(underlying){
      lastUnderlying=underlying;
      const label=`Bid ${underlying.bid ?? '—'} / Ask ${underlying.ask ?? '—'} / Last ${underlying.last ?? '—'}`;
      underlyingHost.querySelector('[data-underlying-quote]')!.textContent=label;
      underlyingHost.querySelector('[data-underlying-quality]')!.textContent=`${et(underlying.as_of)} ET · ${underlyingFresh?'参考行情':value.underlying_error?.retryable?'已过期 · 底层订阅正在恢复':value.underlying_error?'已过期 · '+value.underlying_error.message:'已过期 · 等待底层新报价'}`;
      summary.textContent=`${underlying.bid ?? '—'} / ${underlying.ask ?? '—'} / ${underlying.last ?? '—'}`;
      summary.dataset.stale=String(!underlyingFresh);
      summaryTime.textContent=et(underlying.as_of)+' ET'+(underlyingFresh?'':' · 已过期');
      ['bid','ask','last'].forEach((key,index)=>{const series=underlyingTicks[index];if(finite(underlying[key]) && timestamp(underlying.as_of)>(series.at(-1)?.time ?? 0)){series.push({time:timestamp(underlying.as_of),value:Number(underlying[key]),label:`${et(underlying.as_of)} ET ${key} ${underlying[key]}`});if(series.length>18000)series.shift();}});
      draw();
    }else{
      summary.textContent='— / — / —';summaryTime.textContent='底层报价 '+(value.underlying_status || 'WAITING');
      underlyingHost.querySelector('[data-underlying-quote]')!.textContent='Bid — / Ask — / Last —';
      underlyingHost.querySelector('[data-underlying-quality]')!.textContent=value.underlying_error?`${value.underlying_error.message}${value.underlying_error.retryable?' · 正在恢复':' · 请核对后重试'}`:'底层首帧待接收';
    }
    for(const quote of value.quotes){const priceCard=Array.from(ownAll<HTMLElement>('[data-draft-live-leg]')).find(el=>el.dataset.draftLiveLeg===quote.contract_id);if(priceCard){
      const card=priceCard.closest('[data-leg]')!,fresh=timestamp(value.observed_at)>=timestamp(quote.as_of) && timestamp(value.observed_at)-timestamp(quote.as_of)<=spec.entry_policy.max_quote_age_ms;
      card.querySelector('[data-draft-mid-label]')!.textContent=fresh?'当前 Mid':'快照 Mid';
      for(const [key,amount] of Object.entries({bid:quote.bid,ask:quote.ask,mid:finite(quote.bid)&&finite(quote.ask)?((Number(quote.bid)+Number(quote.ask))/2).toFixed(2):null}))card.querySelector(`[data-draft-quote="${key}"]`)!.textContent=amount==null?'—':String(amount);
      card.querySelectorAll<HTMLElement>('[data-draft-quote]').forEach(field=>field.dataset.stale=String(!fresh));
      priceCard.dataset.observedAt=et(quote.as_of)+' ET';
      priceCard.textContent=`${fresh?'当前报价':'已过期快照'} · ${et(quote.as_of)} ET · ${quote.quality}`;
    }const host=Array.from(ownAll<HTMLElement>('[data-market-leg]')).find(el=>el.dataset.marketLeg===quote.contract_id);if(!host)continue;
      host.querySelector<HTMLElement>('[data-quote-label]')!.dataset.stale=String(timestamp(value.observed_at)-timestamp(quote.as_of)>spec.entry_policy.max_quote_age_ms);
      host.querySelector('[data-quote-label]')!.textContent=`Bid ${quote.bid ?? '—'} / Ask ${quote.ask ?? '—'} · ${timestamp(value.observed_at)-timestamp(quote.as_of)>spec.entry_policy.max_quote_age_ms?'STALE':quote.quality}`;
      const series=ticks.get(quote.contract_id) || [[],[]];
      ['bid','ask'].forEach((key,index)=>{if(finite(quote[key]) && timestamp(quote.as_of)> (series[index].at(-1)?.time ?? 0)){series[index].push(point(quote,key));if(series[index].length>18000)series[index].shift();}});
      ticks.set(quote.contract_id,series);
    }
    draw();
    const netHost=own('#market-net')!;
    if(value.net_liquidation!==null)netHost.querySelector('[data-net-value]')!.textContent=value.net_liquidation;
    netHost.querySelector<HTMLElement>('[data-net-value]')!.dataset.stale=String(value.net_liquidation===null);
    netHost.querySelector('[data-net-quality]')!.textContent=value.net_liquidation===null?`当前估值不可用，保留最后快照 · ${value.quality_reasons.join(' / ')}`:`报价 ${et(value.quote_as_of)} ET · ${value.warnings.join(' / ') || '同步参考估值'}`;
    if(finite(value.net_liquidation) && timestamp(value.quote_as_of)>(net.at(-1)?.time ?? 0)){net.push({time:timestamp(value.quote_as_of),value:Number(value.net_liquidation),label:`${et(value.quote_as_of)} ET 净清算参考 ${value.net_liquidation}`});if(net.length>18000)net.shift();}
    draw();
  }
  async function readFacts(current:AbortSignal){
    if(draftMode)return;
    try{const facts=await request<Row>(`/baskets/${encodeURIComponent(item.basket_id)}/workspace?`+new URLSearchParams({plan_id:item.plan.plan_id}),current);
      if(!current.aborted)workspace.dispatchEvent(new CustomEvent('workspace-observation',{detail:{workspace:facts}}));
    }catch(error){if(!current.aborted)workspace.dispatchEvent(new CustomEvent('workspace-observation',{detail:{workspace_error:{message:marketError(error)}}}));}
  }
  workspace.addEventListener('workspace-price-settled',event=>{if(event.target===workspace)void readFacts(signal);},{signal});
  function start(){
    if(!eligible() || controller || blocked)return;
    const current=controller=new AbortController();
    connectionState('connecting','正在订阅底层与全部期权腿，等待首帧');
    // Read completed facts independently; a slow fact read must never delay quotes.
    void readFacts(current.signal);
    void (async()=>{
      let failures=0;
      try{while(!current.signal.aborted && eligible()){
        const waiting=setTimeout(()=>{if(!current.signal.aborted)connectionState('waiting','已请求订阅，尚未收到首帧；休市可能无新报价，可点击刷新行情重试');},10000);
        try{await watchStream(base+'/events?'+new URLSearchParams(marketContext),current.signal,(value,type)=>{if(type==='market_quote'){clearTimeout(waiting);failures=0;}frame(value,type);});
          if(!current.signal.aborted)invalidate('行情连接已结束，正在恢复推送','retrying');}
        catch(error){if(current.signal.aborted)break;
          if(!(error instanceof StreamTransportError)){blocked=true;invalidate(marketError(error)+' · 请核对后点击刷新行情重试','error');break;}
          invalidate(marketError(error)+' · 正在重试','retrying');}
        finally{clearTimeout(waiting);}
        if(current.signal.aborted || !eligible())break;
        await new Promise<void>(resolve=>{const done=()=>{clearTimeout(timer);current.signal.removeEventListener('abort',done);resolve();};
          const timer=setTimeout(done,Math.min(8000,1000*2**Math.min(failures++,3)));
          current.signal.addEventListener('abort',done,{once:true});});
      }}finally{
        // A terminal API/protocol failure must not leave an inert controller.
        if(controller===current)controller=undefined;
        current.abort();
      }
    })();
  }
  const sync=()=>{if(!eligible()){stop();if(!wantsQuotes())connectionState('idle','进入行情交易台或打开图表时加载行情');return;}start();
    if((chartVisible() || legsChartVisible()) && !loaded && !busy)void history(false);
  };
  bindChartWorkspace(workspace,item,signal,open=>{dialogVisible=open;sync();});
  const position=own('#workspace-position');
  const observer=new IntersectionObserver(entries=>{for(const entry of entries){if(entry.target===body)visible=entry.isIntersecting;else if(entry.target===legsPane?.querySelector('.workspace-pane-body'))legsVisible=entry.isIntersecting;}sync();});
  observer.observe(body);if(legsPane)observer.observe(legsPane.querySelector('.workspace-pane-body')!);
  const mutation=new MutationObserver(sync);mutation.observe(pane,{attributes:true,attributeFilter:['class','hidden']});if(position)mutation.observe(position,{attributes:true,attributeFilter:['class','hidden']});if(legsPane)mutation.observe(legsPane,{attributes:true,attributeFilter:['class','hidden']});
  const settingsObserver=new MutationObserver(sync);
  if(settings){settingsObserver.observe(settings,{attributes:true,attributeFilter:['open']});settings.addEventListener('close',sync,{signal});}
  viewOwner.addEventListener('workspace-view-change',sync,{signal});
  document.addEventListener('visibilitychange',sync,{signal});
  const resetHistory=()=>{historyController?.abort();historyController=undefined;busy=false;loaded=false;};
  pane.querySelector('#market-refresh')!.addEventListener('click',()=>{stop();resetHistory();blocked=false;sync();},{signal});
  timeframe.addEventListener('change',()=>{resetHistory();cursor=null;historyWindow=undefined;bars=[];underlyingBars=[];viewport=undefined;draw();sync();},{signal});
  historyDate.addEventListener('change',()=>{resetHistory();cursor=null;historyWindow=undefined;bars=[];underlyingBars=[];viewport=undefined;draw();sync();},{signal});
  more.addEventListener('click',()=>{if(eligible() && cursor)void history(true);},{signal});
  sync();
  signal.addEventListener('abort',()=>{stop();resetHistory();observer.disconnect();mutation.disconnect();settingsObserver.disconnect();resize.disconnect();if(drawFrame!==undefined)cancelAnimationFrame(drawFrame);},{once:true});
}


