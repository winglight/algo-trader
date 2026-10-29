import {request} from './api';
type Row=Record<string,unknown>;
const row=(value:unknown):Row=>value&&typeof value==='object'?value as Row:{};
const rows=(value:unknown):Row[]=>Array.isArray(value)?value.map(row):[];
const labels:Record<string,string>={CURRENT:'读取时有效',STALE:'已过期',UNKNOWN:'未知',ALLOWED:'允许',DENIED:'不允许',SUPPORTED:'支持',UNSUPPORTED:'不支持',
  NOT_REQUESTED:'尚未读取',
  IMPLEMENTED:'已实现',FIXTURE_VERIFIED:'已实现',PAPER_CERTIFIED:'已实现',LIVE_CERTIFIED:'已实现',
  TEMPORARILY_UNAVAILABLE:'暂不可用',OPTIONS_BUYING_POWER:'期权购买力',AVAILABLE_FUNDS:'可用资金'};

export function accountPage(value:Row,esc:(value:unknown)=>string){
  const target=row(value.execution_target),account=row(value.account),adapter=row(value.adapter);
  const capabilities=row(adapter.evidence);
  const fact=(label:string,item:unknown)=>`<div><dt>${label}</dt><dd>${esc(labels[String(item)]||item)}</dd></div>`;
  const evidence=(source:Row)=>fact('证据时效',source.state)+fact('观察时间 UTC',source.observed_at)+fact('到期时间 UTC',source.expires_at)+(source.error_code?fact('当前错误',source.error_code):'');
  return `<section class="card pad"><div class="card-title"><h2>当前执行账户</h2><a class="button" href="/settings">管理账户连接 ↗</a></div>
    <dl>${fact('券商',target.broker)}${fact('环境',target.environment)}${fact('账户',target.account_id)}${fact('连接配置',target.profile_id)}${fact('执行代次',target.expected_generation)}</dl>
    <p class="section-note">此页展示读取时刻的账户快照，刷新可重新核对，不切换连接。能力检查不等于入场许可；开始时仍需账户、行情、交易时段和风险预检。</p></section>
    <div class="account-evidence-grid"><section class="card pad"><h3>账户权限</h3><div data-account-permissions>${account.state==='NOT_REQUESTED'?'<p>券商权限按需读取；远端请求不阻塞账户与 Adapter 展示。</p><button type="button" data-read-permissions>读取券商账户权限</button>':accountPermissionFacts(account,esc)}</div></section>
    <section class="card pad"><h3>Adapter 与行情能力</h3><dl class="plan-facts">${fact('Adapter',capabilities.adapter_id)}${fact('版本',capabilities.adapter_version)}${fact('能力修订',capabilities.revision)}${fact('当前行情源',value.feed)}${fact('可用行情源',Array.isArray(capabilities.feeds)?capabilities.feeds.join(' / '):null)}${evidence(adapter)}</dl>
    <div class="capability-list">${['discovery','quotes','greeks','history_bars','history_quotes','history_trades','lifecycle_activities','exercise','do_not_exercise','calendar'].map((name,index)=>`<div><span>${['合约资格','当前报价','Greeks','历史 K 线','历史报价','历史成交','生命周期事件','行权','不行权申请','券商日历'][index]}</span><span>${esc(labels[String(row(capabilities[name]).status)]||row(capabilities[name]).status)}</span></div>`).join('')}</div></section></div>
    <section class="card pad"><h3>Adapter 结构能力（非开始交易资格）</h3><p class="section-note">此处仅说明 Adapter 实现。当前计划的资金模型支持范围、风险复核及开始交易资格尚未评估；不代表准备完成、已开始交易或已成交。具体支持范围由实际配置的资金模型决定，不由此表推定。</p>${rows(value.structures).length?`<div class="table-wrap"><table><thead><tr><th>结构 / 路由</th><th>实现状态</th><th>腿数 / 比例上限</th><th>净价步长</th><th>Adapter 检查（不代表可启动）</th></tr></thead><tbody>${rows(value.structures).map(shape=>`<tr><td>${esc(shape.structure)}<small>${esc(shape.route)}</small></td><td>${esc(labels[String(shape.status)]||shape.status)}</td><td>${esc(shape.max_legs)} / ${esc(shape.max_ratio)}</td><td>${esc(shape.net_tick)}</td><td>${shape.capability_ready?'Adapter 读取时可用；资金模型范围未评估':'Adapter 读取时不可用'}${Array.isArray(shape.reason_codes)&&shape.reason_codes.length?`<details><summary>原因</summary><ul>${shape.reason_codes.map(code=>`<li>${esc(code)}</li>`).join('')}</ul></details>`:''}</td></tr>`).join('')}</tbody></table></div>`:'<p class="section-note">当前没有可核对的结构能力。请刷新，或在账户连接设置中核对连接。</p>'}<footer>读取于 ${esc(value.as_of)} UTC</footer></section>`;
}

function accountPermissionFacts(account:Row,esc:(value:unknown)=>string){
  const permissions=row(account.evidence);
  const facts=[['期权批准',permissions.approval_status],['批准等级',permissions.approval_level],['交易权限',permissions.trading_entitlement],['行情权限',permissions.data_entitlement],['生命周期来源',permissions.lifecycle_support],['购买力语义',permissions.bp_semantics],['证据时效',account.state],['观察时间 UTC',account.observed_at],['到期时间 UTC',account.expires_at],['当前错误',account.error_code]];
  return '<dl class="plan-facts">'+facts.map(([label,value])=>'<div><dt>'+label+'</dt><dd>'+esc(labels[String(value)]||value)+'</dd></div>').join('')+'</dl>';
}
export function bindAccountPage(value:Row,signal:AbortSignal,esc:(value:unknown)=>string){
  const host=document.querySelector<HTMLElement>('[data-account-permissions]'),button=host?.querySelector<HTMLButtonElement>('[data-read-permissions]');
  if(!host||!button)return;
  button.addEventListener('click',async()=>{
    button.disabled=true;
    let status=host.querySelector<HTMLElement>('[data-permissions-status]');
    if(!status){status=document.createElement('p');status.dataset.permissionsStatus='';status.setAttribute('role','status');host.append(status);}
    status.textContent='正在读取券商账户权限…';
    try{
      const fresh=await request<Row>('/accounts/current',signal);if(signal.aborted)return;
      if(!['broker','environment','account_id','profile_id','expected_generation'].every(key=>row(value.execution_target)[key]===row(fresh.execution_target)[key]))throw new Error('当前账户连接已变化，请刷新账户页面。');
      host.innerHTML=accountPermissionFacts(row(fresh.account),esc);
    }catch(error){if(!signal.aborted){status.textContent=error instanceof Error?error.message:'券商权限读取失败，可重试。';button.disabled=false;}}
  },{signal});
}

