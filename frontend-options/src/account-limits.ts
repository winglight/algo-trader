import {ApiError,request} from './api';
type Row=Record<string,unknown>;
const row=(value:unknown):Row=>value&&typeof value==='object'?value as Row:{};
export const accountLimitsPanel=()=>`<section class="card pad account-limits"><div class="card-title"><h3>账户风险限额</h3><button id="account-limits-open">查看账户限额</button></div><p class="section-note">同一账户共享风险与购买力限额。保存后用于后续准入检查，已有持仓继续由原保护管理。</p><div id="account-limits-panel" hidden></div></section>`;
export function bindAccountLimits(signal:AbortSignal,esc:(value:unknown)=>string,onError:(error:unknown)=>void,onDirty:()=>void){
  const panel=document.querySelector<HTMLElement>('#account-limits-panel'),open=document.querySelector<HTMLButtonElement>('#account-limits-open');
  if(!panel||!open)return;
  let active=new AbortController(),busy=false;
  signal.addEventListener('abort',()=>active.abort(),{once:true});
  const close=()=>{active.abort();panel.hidden=true;open.disabled=false;};
  const render=(value:Row,saved=false)=>{
    const target=row(value.context),editable=value.can_edit===true;
    if(value.available===false){
      const changed=value.reason_code==='EXECUTION_TARGET_CHANGED';
      panel.innerHTML=`<div class="card-title"><h4>${changed?'当前连接的风险限额尚不可用':'当前账户尚未配置期权风控限额'}</h4><button id="account-limits-close" type="button">收起限额</button></div><p>${esc(target.broker)} · ${esc(target.environment)} · ${esc(target.account_id)}</p><p>${changed?'Risk 留存预算属于之前的连接代次，不能作为当前连接的有效限额。实际开始交易时由原生准入流程核对。':'当前账户尚无可用风险预算。'}</p><p class="section-note">限额数值未知。研究、组合设置和定价准备可继续；此状态不授予交易权限。</p>`;
      panel.querySelector('#account-limits-close')?.addEventListener('click',close);return;
    }
    panel.innerHTML=`<div class="card-title"><h4>${esc(target.broker)} · ${esc(target.environment)} · ${esc(target.account_id)}</h4><button id="account-limits-close" type="button">收起限额</button></div><form id="account-limits-form"><div class="form-grid"><label>账户最大风险现金<input name="max_open_risk_cash" inputmode="decimal" required value="${esc(value.max_open_risk_cash)}" ${editable?'':'readonly'}><small>服务端上限 ${esc(value.server_max_open_risk_cash)}</small></label><label>账户购买力占用上限<input name="bp_limit_cash" inputmode="decimal" required value="${esc(value.bp_limit_cash)}" ${editable?'':'readonly'}><small>服务端上限 ${esc(value.server_bp_limit_cash)}</small></label></div><p class="section-note">以账户币种计价；0 会阻止新增对应风险。限额不能超过服务端政策，不修改资金、账户启用状态或已确认计划。</p>${editable?'<button class="primary">保存账户限额</button>':'<p class="section-note">账户级限额由本地管理员修改。</p>'}</form><dl class="plan-facts"><div><dt>已有风险基数</dt><dd>${esc(value.open_risk_cash)}</dd></div><div><dt>已预占 / 持仓风险</dt><dd>${esc(value.claimed_risk_cash)}</dd></div><div><dt>未反映购买力预占</dt><dd>${esc(value.claimed_bp_cash)}</dd></div><div><dt>设置版本</dt><dd>${esc(value.resource_version)}</dd></div></dl><p class="section-note">${value.configured?'已保存账户设置':'尚未自定义，采用服务端限额'} · 读取于 ${esc(value.as_of)} UTC</p><div role="status">${saved?'账户限额已保存，后续准入检查立即使用。':''}</div>`;
    panel.querySelector('#account-limits-close')?.addEventListener('click',close);
    const form=panel.querySelector<HTMLFormElement>('#account-limits-form')!;
    form.addEventListener('input',onDirty);
    form.addEventListener('submit',async event=>{event.preventDefault();if(!editable||busy||signal.aborted)return;
      const fields=new FormData(form),body={context:value.context,expected_version:value.resource_version,
        max_open_risk_cash:String(fields.get('max_open_risk_cash')),bp_limit_cash:String(fields.get('bp_limit_cash'))};
      const saveSignal=active.signal;busy=true;const controls=Array.from(form.querySelectorAll<HTMLInputElement|HTMLButtonElement>('input,button'));controls.forEach(field=>field.disabled=true);
      try{const result=await request<Row>('/accounts/current/limits',saveSignal,body);if(!saveSignal.aborted&&!signal.aborted)render({...result,can_edit:true},true);}
      catch(error){if(!saveSignal.aborted&&!signal.aborted)onError(error instanceof ApiError&&error.status===409?new Error('账户或限额版本已变化，已保留输入，请收起后重新核对。'):error);}
      finally{busy=false;controls.forEach(field=>field.disabled=false);}
    });
  };
  const read=async()=>{if(signal.aborted)return;active.abort();active=new AbortController();const localSignal=active.signal;open.disabled=true;panel.hidden=false;panel.innerHTML='<p role="status">正在读取账户限额…</p>';
    try{const value=await request<Row>('/accounts/current/limits',localSignal);if(!localSignal.aborted&&!signal.aborted)render(value);}
    catch(error){if(!localSignal.aborted&&!signal.aborted){
      const explained=error instanceof ApiError && error.code==='EXECUTION_TARGET_CHANGED'
        ?new Error('当前账户连接与风险服务保留的准入版本不一致。请核对当前账户及准入配置后重试；账户限额未更改。')
        :error instanceof ApiError && error.code==='ACCOUNT_ADMISSION_UNAVAILABLE'
          ?new Error('风险服务尚无当前账户已核对的风险预算。请先核对账户准入配置；账户限额未更改。'):error;
      const message=explained instanceof Error?explained.message:'账户限额暂时无法读取。';
      panel.innerHTML=`<div class="notice error" role="alert"><h4>账户限额未知</h4><p>${esc(message)}</p>${error instanceof ApiError?`<small>错误码 ${esc(error.code)}</small>`:''}<p>未取得当前账户的有效限额，不能将缺失值视为零或准入通过。</p></div><div class="toolbar"><button type="button" id="account-limits-retry">重新读取限额</button><button type="button" id="account-limits-close">收起限额</button></div>`;
      panel.querySelector('#account-limits-retry')?.addEventListener('click',()=>void read(),{signal:localSignal});
      panel.querySelector('#account-limits-close')?.addEventListener('click',close,{signal:localSignal});
      onError(explained);
    }}
  };
  open.addEventListener('click',()=>void read(),{signal});
}
