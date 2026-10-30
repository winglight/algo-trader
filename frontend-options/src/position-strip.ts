import {basketDisplayName} from './basket-display';
import {request,sessionSubject,subscribeSession} from './api';
import {optionLegIcons} from './option-leg-icons';
import {optionLabel} from './contract-labels';
import {workspaceSpec,workspaceName,workspaceExecutionTarget} from './workspace-model';
import {tradeSummary} from './trade-summary';
import './position-strip.css';
type Row=Record<string,any>;
type Escape=(value:unknown)=>string;
type Page={items:Row[];next_cursor:string|null;pending_projection_rounds?:number;source_error_rounds?:number;as_of?:string};
type Observation={workspace?:Row;net_liquidation?:unknown;market_session?:Row;error?:string;workspace_error?:Row};
const known=(value:unknown)=>value===null||value===undefined?'待核对':String(value);
const finite=(value:unknown)=>(typeof value==='number'||typeof value==='string')&&String(value).trim()!==''&&Number.isFinite(Number(value));
const time=(value:unknown)=>typeof value==='string'&&!isNaN(Date.parse(value))?new Date(value).toLocaleString('zh-CN',{timeZone:'America/New_York',hour12:false})+' ET':'未知';
export const nyTradingDay=(now=new Date())=>new Intl.DateTimeFormat('en-CA',{timeZone:'America/New_York',year:'numeric',month:'2-digit',day:'2-digit'}).format(now);
const number=(value:number)=>Number(value.toFixed(6)).toString();
const current=(row:Row)=>row.projection_current===true&&!row.source_error;
const quantities=(row:Row)=>Object.values(row.quantities||{});
const completeQuantities=(row:Row)=>quantities(row).length>0&&quantities(row).every(finite)&&(!row.position_legs?.length||row.position_legs.every((leg:Row)=>finite(row.quantities?.[leg.leg_id]??row.quantities?.[leg.contract?.contract_id])));
/** Unknown, stale, contradictory and unresolved rows must never disappear as flat. */
export function isClosedPosition(row:Row){
  const values=quantities(row);
  return current(row)&&row.realized===true&&row.reconciliation_complete!==false&&completeQuantities(row)&&values.every(q=>Number(q)===0);
}
const visible=(row:Row)=>!!row.opened_at&&!isClosedPosition(row);
function positionFacts(row:Row,observation?:Observation){
  const snapshot=observation?.workspace,scope=snapshot?.round_id===row.round_id,live=scope&&!observation?.error&&!observation?.workspace_error;
  const position=live?snapshot?.position:null,protection=live?snapshot?.protection:null,legs:Row[]=row.position_legs||[];
  const values=quantities(row),reconciled=current(row)&&row.reconciliation_complete!==false;
  const quantityKnown=reconciled&&completeQuantities(row),exposed=quantityKnown&&values.some(q=>Number(q)!==0);
  const ownership=position?.ownership_complete===true;
  const allLegs=ownership&&legs.length>0&&legs.every(leg=>finite(leg.ratio)&&position.positions?.some((owned:Row)=>owned.leg_id===leg.leg_id&&finite(owned.entry_average)));
  const entry=allLegs?number(legs.reduce((sum,leg)=>sum+Number(leg.ratio)*Number(position.positions.find((owned:Row)=>owned.leg_id===leg.leg_id).entry_average),0)):null;
  const noResidual=position&&Object.keys(position.residual||{}).length===0;
  const multiplier=legs[0]?.contract?.multiplier;
  const net=live&&ownership&&noResidual&&finite(observation?.net_liquidation)?observation!.net_liquidation:ownership&&noResidual&&finite(position?.liquidation_cash)&&Number(position?.matched_groups)>0&&Number(multiplier)>0?number(Number(position.liquidation_cash)/Number(position.matched_groups)/Number(multiplier)):null;
  const qty=ownership&&finite(position?.matched_groups)&&noResidual?`${position.matched_groups} 组`:quantityKnown?values.map(q=>Number(q)>0?'+'+q:String(q)).join(' / ')+' 张':'未知敞口';
  const mode=protection?.exit_policy?.rule?.mode||'net',active=protection?.active===true;
  const stop=active?(mode==='any'||mode==='trailLeg'?'逐腿':mode==='trailSpot'?'底层 '+known(protection.underlying_stop):known(protection.effective_stop_value)):'待核对';
  const take=active?(mode==='any'?'逐腿':known(protection.exit_policy?.take_profit_value)):'待核对';
  const market=observation?.market_session||snapshot?.market_session;
  const closed=quantityKnown&&exposed&&(market?.is_open===false||market?.status==='CLOSED');
  const state=!current(row)?'事实待更新':!quantityKnown?'敞口待核对':!exposed?'待终态对账':position&&Object.keys(position.residual||{}).length?'残余腿 · 需核对':closed?'休市持仓':'持仓中';
  return {position,protection,entry,net,qty,stop,take,closed,state,pnl:live&&ownership?position?.unrealized_gross_cash:null,live};
}
const name=basketDisplayName;
function compactRow(row:Row,esc:Escape,observation?:Observation){
  const facts=positionFacts(row,observation),title=observation?.error||observation?.workspace_error?.message||'按实际持仓估值；缺少当前快照时不推算';
  const metric=(label:string,value:unknown,key:string)=>`<div><dt>${label}</dt><dd data-position-value="${key}">${esc(known(value))}</dd></div>`;
  return `<article class="position-strip-card" data-position-round="${esc(row.round_id)}"><header><a data-nav href="/options/baskets/${encodeURIComponent(row.basket_id)}">${esc(name(row))}${optionLegIcons(row.position_legs,{compact:true,focusable:false})}</a><button type="button" data-position-detail="${esc(row.round_id)}" aria-label="查看${esc(name(row))}第 ${esc(row.round_no)} 轮持仓详情">详情</button></header><p>第 ${esc(row.round_no)} 轮 · ${facts.state}</p><dl title="${esc(title)}">${metric('入场均价',facts.entry,'entry')}${metric('当前净价',facts.net,'net')}${metric('实际仓位',facts.qty,'quantity')}${metric('浮动 PnL · 未扣费',facts.pnl,'pnl')}</dl><div class="position-strip-risk"><span class="position-stop">SL ${esc(facts.stop)}</span><span class="position-take">TP ${esc(facts.take)}</span></div></article>`;
}
/** Today's positions only; prior trading days remain in the full records view. */
export function positionStripCards(items:Row[],esc:Escape,observations=new Map<string,Observation>(),day=nyTradingDay()){
  const unique=[...new Map(items.filter(row=>row.trade_date===day&&visible(row)).map(row=>[row.round_id,row])).values()];
  return unique.length?unique.map(row=>compactRow(row,esc,observations.get(row.round_id))).join(''):'<p class="position-strip-empty">今日暂无可展示的持仓。历史轮次请查看交易记录；事实缺失以同步状态为准。</p>';
}
export function positionDetail(row:Row,esc:Escape,observation?:Observation){
  const facts=positionFacts(row,observation),legs:Row[]=row.position_legs||[],valid=current(row),fees=valid?row.fees_cash:null;
  const fact=(label:string,value:unknown)=>`<div><dt>${label}</dt><dd>${esc(known(value))}</dd></div>`;
  const q=(leg:Row)=>valid?(row.quantities?.[leg.leg_id]??row.quantities?.[leg.contract?.contract_id]):null;
  return `<header><div><h2 id="position-detail-title">${esc(name(row))} · 第 ${esc(row.round_no)} 轮</h2><p>${facts.state}</p></div><button type="button" data-position-close aria-label="关闭持仓详情">×</button></header><dl class="position-detail-facts">${fact('组合 ID',row.basket_id)}${fact('轮次 ID',row.round_id)}${fact('归属数量',facts.qty)}${fact('计划版本',row.plan_version)}${fact('持仓浮盈 · 未扣费',facts.pnl)}${fact('本轮已实现 · 未扣费',facts.position?.realized_gross_cash)}${fact('手续费',fees)}${fact('费用状态',fees===null||fees===undefined?'未知':row.fees_status==='FINAL'?'已确认':'暂计')}${fact('归属事实时间',time(row.source_as_of))}${fact('当前估值时间',time(facts.position?.quote_as_of))}${fact('保护状态',facts.protection?.status)}${fact('保护版本',facts.protection?.resource_version)}</dl><h3>逐腿实际仓位</h3><div class="table-wrap"><table><thead><tr><th>合约</th><th>比例</th><th>实际张数</th><th>已预留平仓</th><th>剩余持仓均价</th></tr></thead><tbody>${legs.map(leg=>{const owned=facts.position?.positions?.find((value:Row)=>value.leg_id===leg.leg_id);return `<tr><td>${esc(leg.contract?optionLabel(leg.contract):leg.leg_id)}<small>${esc(leg.contract?.expiry??'')}</small></td><td>${esc(known(leg.ratio))}</td><td>${esc(known(q(leg)))}</td><td>${esc(known(owned?.reserved_close_contracts))}</td><td>${esc(known(owned?.entry_average))}</td></tr>`;}).join('')}</tbody></table></div>${valid?tradeSummary(row.trade_legs,esc):'<p class="position-strip-warning">成交投影已过期，金额和数量待核对。</p>'}${row.quality_reasons?.length?`<p class="position-strip-warning">${row.quality_reasons.map(esc).join(' / ')}</p>`:''}${facts.position?.quality_reasons?.length?`<p class="position-strip-warning">估值：${facts.position.quality_reasons.map(esc).join(' / ')}</p>`:''}<p class="section-note">成交均价及数量只读。当前净价按实际匹配组数折算，含残余腿时不推算；浮动 PnL 未扣费。归属、保护和委托以本轮回执为准。</p><footer><a class="button" data-nav href="/options/rounds/${encodeURIComponent(row.round_id)}">成交 / 费用 / 归属 / 委托回执 →</a><a class="button" data-nav href="/options/baskets/${encodeURIComponent(row.basket_id)}">打开组合与风险操作</a><button type="button" data-position-close>返回持仓</button></footer>`;
}

/** Retained performance projection, plus bounded owned workspace snapshots. No trade commands. */
export function bindPositionStrip(panel:HTMLElement,item:Row,signal:AbortSignal,esc:Escape){
  const target=workspaceExecutionTarget(item);
  const host=document.createElement('section');host.className='position-strip';host.setAttribute('aria-label','今日期权持仓');
  host.innerHTML='<header class="position-strip-heading"><div><h2>今日持仓</h2><p data-strip-scope></p></div><div><a data-nav href="/options/performance">交易记录 →</a><button type="button" data-strip-refresh>刷新持仓</button></div></header><p data-strip-status role="status"></p><div class="position-strip-track" tabindex="0" role="region" aria-label="今日持仓横栏，可横向滚动"></div><footer><button type="button" data-strip-more hidden>加载更多持仓</button></footer><dialog class="position-detail-dialog" aria-labelledby="position-detail-title"></dialog>';
  panel.append(host);panel.classList.add('has-position-strip');
  const track=host.querySelector<HTMLElement>('.position-strip-track')!,status=host.querySelector<HTMLElement>('[data-strip-status]')!,refresh=host.querySelector<HTMLButtonElement>('[data-strip-refresh]')!,more=host.querySelector<HTMLButtonElement>('[data-strip-more]')!,dialog=host.querySelector<HTMLDialogElement>('dialog')!;
  const scope=host.querySelector<HTMLElement>('[data-strip-scope]')!;
  let reading:AbortController|undefined,refreshTimer:ReturnType<typeof setTimeout>|undefined,rows:Row[]=[],cursor:string|null=null,revision=0,detailId:string|undefined,needsRefresh=false,loading=false;
  const observations=new Map<string,Observation>(),subject=sessionSubject();
  const live=()=>!signal.aborted&&host.isConnected&&subject===sessionSubject();
  const draw=()=>{
    const scroll=track.scrollLeft;
    const focusedRound=track.contains(document.activeElement)?(document.activeElement as HTMLElement).dataset.positionDetail:undefined;
    track.innerHTML=positionStripCards(rows,esc,observations,day);track.scrollLeft=scroll;
    if(focusedRound)Array.from(track.querySelectorAll<HTMLElement>('[data-position-detail]')).find(button=>button.dataset.positionDetail===focusedRound)?.focus({preventScroll:true});
    if(dialog.open&&detailId){
      const row=rows.find(value=>value.round_id===detailId);if(!row){dialog.innerHTML=`<header><h2 id="position-detail-title">持仓记录已更新</h2><button type="button" data-position-close aria-label="关闭持仓详情">×</button></header><p>该轮次已不在当前持仓页。请查看完整成交与终态回执。</p><a class="button" data-nav href="/options/rounds/${encodeURIComponent(detailId)}">查看本轮记录 →</a>`;return;}
      const focused=Array.from(dialog.querySelectorAll<HTMLElement>('button,a')).indexOf(document.activeElement as HTMLElement),top=dialog.scrollTop;
      dialog.innerHTML=positionDetail(row,esc,observations.get(detailId));dialog.scrollTop=top;
      if(focused>=0)dialog.querySelectorAll<HTMLElement>('button,a')[focused]?.focus({preventScroll:true});
    }
  };
  const stop=()=>{reading?.abort();clearTimeout(refreshTimer);++revision;};
  signal.addEventListener('abort',()=>{stop();unsubscribe();dialog.close();host.remove();panel.classList.remove('has-position-strip');},{once:true});
  const unsubscribe=subscribeSession(()=>{stop();rows=[];observations.clear();cursor=null;track.replaceChildren();dialog.close();more.hidden=true;refresh.disabled=true;status.textContent='执行身份已变化，正在重新读取页面。';});
  if(!target?.account_id||!target?.broker||!['PAPER','LIVE'].includes(target?.environment)){
    scope.textContent='当前组合尚无明确执行账户；不混合不同账户或模拟/实盘仓位。';refresh.disabled=true;return;
  }
  let day=item.round_occupancy?.trade_date||nyTradingDay();
  scope.textContent=`纽约 ${day} · ${target.environment==='LIVE'?'实盘':'模拟'} · ${target.broker} · 同一执行账户 · 浮动 PnL 未扣费；已平仓见交易记录。`;
  const base=new URLSearchParams({view:'rounds',environment:target.environment,broker:target.broker,account_id:target.account_id,limit:'50',include_position_legs:'true',executed_only:'true',open_positions_only:'true'});
  async function snapshots(source:Row[],active:AbortController,version:number){
    const queue=source.filter(row=>visible(row)&&row.plan_id);
    await Promise.all(Array.from({length:Math.min(3,queue.length)},async()=>{
      while(queue.length&&!needsRefresh&&!active.signal.aborted&&live()&&version===revision){
        const row=queue.shift()!;try{
          const snapshot=await request<Row>(`/baskets/${encodeURIComponent(row.basket_id)}/workspace?`+new URLSearchParams({plan_id:row.plan_id}),active.signal);
          if(!needsRefresh&&!active.signal.aborted&&live()&&version===revision&&snapshot.round_id===row.round_id){const prior=observations.get(row.round_id);if(!prior?.workspace?.observed_at||!snapshot.observed_at||Date.parse(snapshot.observed_at)>=Date.parse(prior.workspace.observed_at))observations.set(row.round_id,{workspace:snapshot,market_session:snapshot.market_session});draw();}
        }catch(error){if(!needsRefresh&&!active.signal.aborted&&live()&&version===revision){observations.set(row.round_id,{workspace_error:{message:error instanceof Error?error.message:'本轮快照待核对'}});draw();}}
      }
    }));
  }
  async function load(append=false){
    if(!live()||document.hidden||loading){needsRefresh=true;return;}
    loading=true;
    clearTimeout(refreshTimer);needsRefresh=false;reading?.abort();const active=reading=new AbortController(),version=++revision;
    refresh.disabled=true;more.disabled=true;host.setAttribute('aria-busy','true');status.textContent='正在同步实际持仓与归属…';
    const query=new URLSearchParams(base);query.set('trade_date',day);if(append&&cursor)query.set('cursor',cursor);
    try{
      const page=await request<Page>('/performance?'+query,active.signal);
      if(needsRefresh||active.signal.aborted||!live()||version!==revision)return;
      const todayItems=page.items.filter(row=>row.trade_date===day);
      rows=append?[...rows,...todayItems]:todayItems;for(const row of page.items)observations.delete(row.round_id);cursor=page.next_cursor;draw();
      status.textContent=`事实时间 ${time(page.as_of)}。${page.pending_projection_rounds?` ${page.pending_projection_rounds} 轮事实待采集，当前列表不完整。`:''}${page.source_error_rounds?` ${page.source_error_rounds} 轮来源不可用。`:''}${cursor?' 尚有更多持仓。':''}`;more.hidden=!cursor;
      await snapshots(todayItems,active,version);
    }catch(error){
      if(active.signal.aborted||!live()||version!==revision)return;
      rows=rows.map(row=>({...row,projection_current:false}));observations.clear();cursor=null;more.hidden=true;draw();
      status.textContent=`持仓读取失败：${error instanceof Error?error.message:'未知错误'}。已保留待核对记录，未把未知仓位记为零。`;
    }finally{if(version===revision&&live()){reading=undefined;loading=false;refresh.disabled=false;more.disabled=false;host.setAttribute('aria-busy','false');if(needsRefresh&&!document.hidden)refreshTimer=setTimeout(()=>void load(),150);}}
  }
  refresh.addEventListener('click',()=>void load(),{signal});more.addEventListener('click',()=>void load(true),{signal});
  host.addEventListener('click',event=>{const button=(event.target as Element).closest<HTMLElement>('[data-position-detail],[data-position-close]');if(!button)return;if(button.hasAttribute('data-position-close')){dialog.close();return;}const row=rows.find(value=>value.round_id===button.dataset.positionDetail);if(!row)return;detailId=row.round_id;dialog.innerHTML=positionDetail(row,esc,observations.get(row.round_id));dialog.showModal();},{signal});
  dialog.addEventListener('close',()=>Array.from(track.querySelectorAll<HTMLElement>('[data-position-detail]')).find(button=>button.dataset.positionDetail===detailId)?.focus({preventScroll:true}),{signal});
  panel.addEventListener('position-facts-updated',event=>{const source=(event as CustomEvent<Row>).detail?.execution_target;if(source && (source.account_id!==target.account_id||source.environment!==target.environment||source.broker!==target.broker))return;clearTimeout(refreshTimer);needsRefresh=true;rows=rows.map(row=>({...row,projection_current:false}));observations.clear();draw();cursor=null;more.hidden=true;status.textContent='收到成交或轮次更新，正在自动同步持仓…';if(!document.hidden&&!loading)refreshTimer=setTimeout(()=>void load(),150);},{signal});
  panel.addEventListener('workspace-observation',event=>{
    const detail=(event as CustomEvent<Row>).detail||{},basket=detail.basket_id||item.basket_id;
    if(!live())return;
    let updated=false;
    for(const row of rows.filter(row=>row.basket_id===basket)){
      if(detail.workspace&&detail.workspace.round_id!==row.round_id)continue;
      const prior=observations.get(row.round_id)||{};
      if(detail.workspace&&prior.workspace?.observed_at&&detail.workspace.observed_at&&Date.parse(detail.workspace.observed_at)<Date.parse(prior.workspace.observed_at))continue;
      updated=true;observations.set(row.round_id,detail.error||detail.workspace_error?{...prior,error:detail.error,workspace_error:detail.workspace_error}:{...prior,...detail,error:undefined,workspace_error:undefined});
    }
    if(updated)draw();
  },{signal,capture:true});
  // Retained facts and the detail dialog survive tab switches. Only an actual
  // source event queued while hidden (or a first deferred load) needs a read.
  document.addEventListener('visibilitychange',()=>{
    if(document.hidden)return;
    const today=nyTradingDay();
    if(today!==day){day=today;rows=[];observations.clear();cursor=null;dialog.close();draw();scope.textContent=(scope.textContent||'').replace(/纽约 \d{4}-\d{2}-\d{2}/,'纽约 '+day);needsRefresh=true;}
    if(needsRefresh)void load();
  },{signal});
  void load();
}
