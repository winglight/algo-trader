import {optionLabel} from './contract-labels';
type Row=Record<string,unknown>;
const object=(value:unknown):Row=>value && typeof value==='object'?value as Row:{};
const rows=(value:unknown):Row[]=>Array.isArray(value)?value.map(object):[];
const structures:Record<string,string>={LONG_CALL:'买入看涨',LONG_PUT:'买入看跌',CALL_DEBIT_VERTICAL:'牛市看涨价差',PUT_DEBIT_VERTICAL:'熊市看跌价差',CALL_CREDIT_VERTICAL:'熊市看涨信用价差',PUT_CREDIT_VERTICAL:'牛市看跌信用价差',IRON_CONDOR:'铁鹰式',IRON_BUTTERFLY:'铁蝶式',CALL_BUTTERFLY:'看涨蝶式',LONG_STRADDLE:'买入跨式',LONG_STRANGLE:'买入宽跨式'};
export function basketLibrary(page:{items:Row[];counts?:Row},esc:(v:unknown)=>string,badge:(v:unknown)=>string){
  const counts=page.counts || {};
  return `<div class="library-metrics">${[['独立组合','total'],['草案','draft'],['已确认','ready'],['运行中','running']].map(([label,key])=>`<div><label>${label}</label><strong>${esc(counts[key])}</strong></div>`).join('')}</div><div class="local-basket-grid">${page.items.map(item=>{
    const context=object(item.execution_target),legs=rows(item.leg_summary),structure=structures[String(item.structure)] || '期权交易组合';
    return `<article class="local-basket-card"><header><small>${esc(item.underlying)} · ${esc(context.broker)} / ${esc(context.environment)}</small>${badge(item.status)}</header><h2>${esc(item.underlying)} · ${esc(structure)}</h2><div class="basket-tags"><span class="badge neutral">${esc(structure)}</span><span class="badge neutral">${esc(legs[0]?.expiry)}</span></div><div class="basket-mini-legs">${legs.map(leg=>`<div><span><b>${Number(leg.ratio)>0?'买':'卖'} ${Math.abs(Number(leg.ratio))}${item.groups==null?' 比例':' × '+esc(item.groups)+' 组'}</b> ${esc(optionLabel({...leg,underlying:item.underlying}))}</span><span>参考 ${esc(leg.reference_price)}</span></div>`).join('')}</div><div class="basket-net"><span>${item.plan_version?'确认':'草案'}净限价</span><b>${esc(item.entry_signed_limit)}</b></div><footer><small>${legs.length} 个合约 · ${item.plan_version?'计划 v'+esc(item.plan_version):'尚未确认计划'}</small><button data-detail="${esc(item.basket_id)}" data-path="baskets">估价与交易 →</button></footer></article>`;
  }).join('')}</div>${!page.items.length?'<div class="empty"><h2>暂无本地交易组合</h2><p>从导入组合包接收并接受研究组合后，在这里独立设置交易计划。</p><a class="button" data-nav href="/options/inbox">导入研究组合 →</a></div>':''}`;
}
