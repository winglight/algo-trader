import {request,sessionSubject,subscribeSession} from './api';
import {optionLegIcons} from './option-leg-icons';
import {optionLabel} from './contract-labels';
import {workspaceSpec} from './workspace-model';
import {tradeSummary} from './trade-summary';
import './position-strip.css';
type Row=Record<string,any>;
type Escape=(value:unknown)=>string;
type Page={items:Row[];next_cursor:string|null;pending_projection_rounds?:number;source_error_rounds?:number;as_of?:string};
const known=(value:unknown)=>value===null||value===undefined?'未知':String(value);
const time=(value:unknown)=>typeof value==='string'&&!isNaN(Date.parse(value))?new Date(value).toLocaleString('zh-CN',{timeZone:'America/New_York',hour12:false})+' ET':'未知';

/** Group by immutable basket identity, retaining each distinct execution round. */
export function positionStripCards(items:Row[],esc:Escape){
  const groups=new Map<string,Row[]>();
  for(const item of items){
    // A prepared plan or an unfilled order is not an opened position.
    if(!item.opened_at)continue;
    const group=groups.get(item.basket_id)||[];
    if(!group.some(row=>row.round_id===item.round_id))group.push(item);
    groups.set(item.basket_id,group);
  }
  return [...groups].map(([id,rounds])=>`<article class="position-strip-group"><header><strong>${esc(rounds[0].underlying)} · 组合</strong><a data-nav href="/options/baskets/${encodeURIComponent(id)}" title="${esc(id)}">${esc(id.slice(0,12))}</a></header>${rounds.map(item=>{
    const current=item.projection_current===true&&!item.source_error;
    const settled=current&&item.realized===true;
    const legs:Array<Row>=item.position_legs||[];
    const quantities:Row=item.quantities||{};
    const exposed=current&&Object.values(quantities).some(q=>Number(q)!==0);
    const status=!current?'事实待更新':settled?'已平仓':exposed?'持仓中':'待终态对账';
    const fees=current?item.fees_cash:null;
    const feeStatus=fees===null||fees===undefined?'费用未知':item.fees_status==='FINAL'?'已确认':'暂计';
    return `<section class="position-strip-round"><div class="position-strip-state"><a data-nav href="/options/rounds/${encodeURIComponent(item.round_id)}">第 ${esc(item.round_no)} 轮${optionLegIcons(legs,{compact:true,focusable:false})}</a><span>${status}</span></div><div class="position-strip-cash"><span>已实现 PnL <strong>${esc(known(settled?item.net_pnl:null))}</strong></span><span>手续费 <strong>${esc(known(fees))}</strong><small>${feeStatus}</small></span></div><small>${legs.length} 条期权腿 · 实际合约张数（非计划组数）</small><ul>${(legs.length?legs:Object.keys(quantities).map(leg_id=>({leg_id}))).map((leg:Row)=>`<li><span>${esc(leg.contract?optionLabel(leg.contract):leg.leg_id)}${leg.contract?` <small>${esc(leg.contract.expiry)}</small>`:''}</span><strong>${esc(known(current?(quantities[leg.leg_id]??quantities[leg.contract?.contract_id]):null))}</strong></li>`).join('')}</ul>${current?tradeSummary(item.trade_legs,esc):''}<small>持仓/费用事实：${esc(time(item.source_as_of))}</small>${!current?'<p class="position-strip-warning">投影已过期或来源不可用；数量、PnL 和费用暂不显示。</p>':!settled?'<small>未平仓不推算净收益；实时浮盈见所选组合的实际持仓区。</small>':''}${item.quality_reasons?.length?`<p class="position-strip-warning">${item.quality_reasons.map(esc).join(' / ')}</p>`:''}</section>`;
  }).join('')}</article>`).join('');
}

/** Read-only retained Orders projection. Never sends a command or polls the broker. */
export function bindPositionStrip(panel:HTMLElement,item:Row,signal:AbortSignal,esc:Escape){
  const target=item.execution_target||workspaceSpec(item).execution_target;
  const host=document.createElement('section');host.className='position-strip';host.setAttribute('aria-label','期权仓位与已平仓记录');
  host.innerHTML='<header class="position-strip-heading"><div><h2>期权仓位与已平仓记录</h2><p data-strip-scope></p></div><div><button type="button" data-strip-refresh>刷新仓位记录</button><button type="button" data-strip-left aria-label="向左滚动仓位">←</button><button type="button" data-strip-right aria-label="向右滚动仓位">→</button></div></header><p data-strip-status role="status"></p><div class="position-strip-track" tabindex="0" role="region" aria-label="按组合分组的期权仓位，可左右滚动"></div><footer><button type="button" data-strip-more hidden>加载更多记录</button></footer>';
  panel.append(host);
  const track=host.querySelector<HTMLElement>('.position-strip-track')!,status=host.querySelector<HTMLElement>('[data-strip-status]')!,refresh=host.querySelector<HTMLButtonElement>('[data-strip-refresh]')!,more=host.querySelector<HTMLButtonElement>('[data-strip-more]')!;
  const scope=host.querySelector<HTMLElement>('[data-strip-scope]')!;
  if(!target?.account_id||!target?.broker||!['PAPER','LIVE'].includes(target?.environment)){
    scope.textContent='当前组合尚无明确执行账户；不混合不同账户或模拟/实盘仓位。';refresh.disabled=true;return;
  }
  scope.textContent=`${target.environment==='LIVE'?'实盘':'模拟'} · ${target.broker} · 当前组合相同执行账户的所有组合，包含已归档组合。金额沿用成交账本币种。`;
  const subject=sessionSubject();let rows:Row[]=[],cursor:string|null=null,reading:AbortController|undefined,revision=0;
  const base=new URLSearchParams({view:'rounds',environment:target.environment,broker:target.broker,account_id:target.account_id,limit:'50',include_position_legs:'true',executed_only:'true'});
  async function load(append=false){
    if(signal.aborted||document.hidden)return;
    reading?.abort();const active=reading=new AbortController(),version=++revision;
    refresh.disabled=true;more.disabled=true;host.setAttribute('aria-busy','true');status.textContent='正在读取已保留的实际成交与仓位…';
    const query=new URLSearchParams(base);if(append&&cursor)query.set('cursor',cursor);
    try{
      const page=await request<Page>('/performance?'+query,active.signal);
      if(active.signal.aborted||signal.aborted||version!==revision||subject!==sessionSubject()||!host.isConnected)return;
      rows=append?[...rows,...page.items]:page.items;cursor=page.next_cursor;
      const scroll=track.scrollLeft;track.innerHTML=positionStripCards(rows,esc)||'<p class="position-strip-empty">此批记录中暂无有实际开仓成交的期权仓位。</p>';track.scrollLeft=append?scroll:0;
      status.textContent=`读取于 ${time(page.as_of)}。${page.pending_projection_rounds?` ${page.pending_projection_rounds} 轮事实待采集，当前列表不完整。`:''}${page.source_error_rounds?` ${page.source_error_rounds} 轮来源不可用。`:''}${cursor?' 尚有更多记录，请继续加载。':''}`;
      more.hidden=!cursor;
    }catch(error){
      if(active.signal.aborted||signal.aborted||version!==revision||subject!==sessionSubject())return;
      // Never retain apparently current cash/quantities after a failed refresh.
      track.replaceChildren();rows=[];cursor=null;more.hidden=true;
      status.textContent=`仓位记录读取失败：${error instanceof Error?error.message:'未知错误'}。请刷新从首批重新读取。`;
    }finally{if(version===revision&&!signal.aborted){refresh.disabled=false;more.disabled=false;host.setAttribute('aria-busy','false');}}
  }
  refresh.addEventListener('click',()=>void load(),{signal});more.addEventListener('click',()=>void load(true),{signal});
  for(const [selector,direction] of [['[data-strip-left]',-1],['[data-strip-right]',1]] as const)host.querySelector(selector)!.addEventListener('click',()=>track.scrollBy({left:direction*Math.max(280,track.clientWidth*.8),behavior:'smooth'}),{signal});
  panel.addEventListener('position-facts-updated',()=>{reading?.abort();++revision;refresh.disabled=false;more.disabled=false;host.setAttribute('aria-busy','false');rows=rows.map(row=>({...row,projection_current:false}));track.innerHTML=positionStripCards(rows,esc);cursor=null;more.hidden=true;status.textContent='仓位事实已有更新；上次快照已过期，数量和金额已隐藏，请刷新。';},{signal});
  const unsubscribe=subscribeSession(()=>{reading?.abort();++revision;rows=[];cursor=null;track.replaceChildren();more.hidden=true;refresh.disabled=true;status.textContent='执行身份已变化，正在重新读取页面。';});
  document.addEventListener('visibilitychange',()=>{if(document.hidden){reading?.abort();refresh.disabled=false;more.disabled=false;host.setAttribute('aria-busy','false');status.textContent='已暂停读取；返回后请刷新仓位记录。';}},{signal});
  signal.addEventListener('abort',()=>{reading?.abort();unsubscribe();host.remove();},{once:true});
  void load();
}
