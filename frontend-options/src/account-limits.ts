import {ApiError,request} from './api';
type Row=Record<string,unknown>;
const row=(value:unknown):Row=>value&&typeof value==='object'?value as Row:{};
export const accountLimitsPanel=()=>`<section class="card pad account-limits"><div class="card-title"><h3>账户风险限额</h3><button id="account-limits-open">编辑账户限额</button></div><p class="section-note">按账户保存你的风险与购买力限制；保存设置不下单、不切换账户。</p><dialog class="proposal-dialog" id="account-limits-panel" aria-label="账户风险限额" hidden></dialog></section>`;
export function bindAccountLimits(signal:AbortSignal,esc:(value:unknown)=>string,onError:(error:unknown)=>void,onDirty:()=>void){
  const panel=document.querySelector<HTMLDialogElement>('#account-limits-panel'),open=document.querySelector<HTMLButtonElement>('#account-limits-open');
  if(!panel||!open)return;
  let active=new AbortController(),busy=false;
  const close=()=>{active.abort();if(panel.open)panel.close();panel.hidden=true;open.disabled=false;};
  signal.addEventListener('abort',close,{once:true});
  panel.addEventListener('cancel',event=>{event.preventDefault();close();},{signal});
  const render=(value:Row,saved=false)=>{
    const target=row(value.context),editable=value.can_edit===true;
    const amount=(key:string)=>value[key]==null?'':esc(value[key]);
    panel.innerHTML=`<div class="card-title"><h4>${esc(target.broker)} · ${esc(target.environment)} · ${esc(target.account_id)}</h4><button id="account-limits-close" type="button">关闭</button></div><form id="account-limits-form"><div class="form-grid"><label>账户最大风险现金<input name="max_open_risk_cash" inputmode="decimal" required value="${amount('max_open_risk_cash')}" ${editable?'':'readonly'}></label><label>账户购买力占用上限<input name="bp_limit_cash" inputmode="decimal" required value="${amount('bp_limit_cash')}" ${editable?'':'readonly'}></label></div><p class="section-note">以账户币种计价；填写非负金额，0 表示不增加对应风险。设置独立保存；不改变券商权限、真实资金或已有持仓。</p>${editable?'<button class="primary">保存账户限额</button>':'<p class="section-note">请使用有账户设置权限的本地用户编辑。</p>'}</form><p class="section-note">${value.configured?'已保存账户设置':'请填写你的账户限制'} · 设置版本 ${esc(value.resource_version)}</p><div role="status">${saved?'账户限额已保存。':''}</div>`;
    panel.querySelector('#account-limits-close')?.addEventListener('click',close);
    const form=panel.querySelector<HTMLFormElement>('#account-limits-form')!;
    form.addEventListener('input',onDirty);
    form.addEventListener('submit',async event=>{event.preventDefault();if(!editable||busy||signal.aborted)return;
      const fields=new FormData(form),body={context:value.context,expected_version:value.resource_version,
        max_open_risk_cash:String(fields.get('max_open_risk_cash')),bp_limit_cash:String(fields.get('bp_limit_cash'))};
      const saveSignal=active.signal;busy=true;const controls=Array.from(form.querySelectorAll<HTMLInputElement|HTMLButtonElement>('input,button'));controls.forEach(field=>field.disabled=true);
      try{const result=await request<Row>('/accounts/current/limits',saveSignal,body);if(!saveSignal.aborted&&!signal.aborted)render({...result,can_edit:editable},true);}
      catch(error){if(!saveSignal.aborted&&!signal.aborted)onError(error instanceof ApiError&&error.status===409?new Error('账户或限额版本已变化，已保留输入，请关闭后重新核对。'):error);}
      finally{busy=false;controls.forEach(field=>field.disabled=false);}
    });
  };
  const read=async()=>{if(signal.aborted)return;active.abort();active=new AbortController();const localSignal=active.signal;open.disabled=true;panel.hidden=false;if(!panel.open)panel.showModal();panel.innerHTML='<p role="status">正在读取账户设置…</p><button id="account-limits-close" type="button">关闭</button>';
    panel.querySelector('#account-limits-close')?.addEventListener('click',close,{signal:localSignal});
    try{const value=await request<Row>('/accounts/current/limits',localSignal);if(!localSignal.aborted&&!signal.aborted)render(value);}
    catch(error){if(!localSignal.aborted&&!signal.aborted){
      const message=error instanceof Error?error.message:'账户设置暂时无法读取。';
      panel.innerHTML=`<div class="notice error" role="alert"><h4>账户设置读取失败</h4><p>${esc(message)}</p>${error instanceof ApiError?`<small>错误码 ${esc(error.code)}</small>`:''}</div><div class="toolbar"><button type="button" id="account-limits-retry">重新读取</button><button type="button" id="account-limits-close">关闭</button></div>`;
      panel.querySelector('#account-limits-retry')?.addEventListener('click',()=>void read(),{signal:localSignal});
      panel.querySelector('#account-limits-close')?.addEventListener('click',close,{signal:localSignal});
      onError(error);
    }}
  };
  open.addEventListener('click',()=>void read(),{signal});
}
