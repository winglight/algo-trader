import {optionLegIcons} from './option-leg-icons';
import {request} from './api';
type Row=Record<string,any>;
export const notificationNames:Row={'import.command.receive':'组合包已接收','import.command.review':'本地复核已请求','import.command.accept':'组合已接受为草案','import.state':'导入状态已更新','command.preferences':'交易参数已保存','command.draft':'交易草案已保存','command.confirm':'价格计划已确认','command.start':'本轮开始请求已受理','command.stop':'停止新开仓请求已受理','round.state':'交易轮次状态更新','grant.state':'入场许可状态更新','control.state':'交易操作状态更新','command.workspace_estimate':'逐腿估价已完成','command.proposal':'方案比较已生成','command.adopt':'价格方案已采用'};
export function notificationsPage(page:Row,esc:(value:unknown)=>string){
 return `<div class="notification-toolbar"><label><input type="checkbox" data-notification-unread ${page.unread_only?'checked':''}>只看未读</label><span>未读 ${esc(page.unread_count)} 条</span></div>
 <section class="notification-list" aria-label="交易通知列表">${page.items.length?page.items.map((item:Row)=>`<article class="notification-item ${item.is_read?'read':''}"><div><strong>${esc(notificationNames[item.event_type]??'本地状态更新')}</strong><time>${esc(new Intl.DateTimeFormat('zh-CN',{timeZone:'America/New_York',dateStyle:'short',timeStyle:'medium'}).format(new Date(item.event_time)))} ET</time></div><p>${esc(({LocalBasket:'交易组合',ExecutionRound:'交易轮次',Import:'组合导入',EntryGrant:'入场许可',LocalControl:'交易操作',ExecutionResearch:'研究回传'} as Row)[item.aggregate_type]??'本地记录')} · ${esc(item.execution_target?.broker??'本地')} · ${esc(item.execution_target?.environment??'—')}</p><div class="actions"><a class="button" data-nav href="/options/audit/${encodeURIComponent(item.sequence)}">查看详情</a>${item.aggregate_type==='LocalBasket'&&typeof item.aggregate_id==='string'&&item.aggregate_id.trim()?`<a class="button" data-nav href="/options/baskets/${esc(encodeURIComponent(item.aggregate_id))}">查看组合${optionLegIcons(undefined,{compact:true,focusable:false})}</a>`:''}${item.is_read?'<span class="badge">已读</span>':`<button data-notification-read="${esc(item.sequence)}">标为已读</button>`}</div></article>`).join(''):'<div class="empty">当前没有符合条件的交易通知。</div>'}</section>
 <p class="notice">通知来自本地持久事件。标为已读只改变通知显示状态；不会确认价格、开始交易或更改订单与保护。</p><footer><span>读取于 ${esc(page.as_of)}</span>${page.next_cursor?'<button id="next">更早通知</button>':''}</footer>`;
}
export function bindNotifications(page:Row,signal:AbortSignal,refresh:()=>unknown,onError:(error:unknown)=>void,navigate:(path:string)=>void){
 const mark=async(button:HTMLButtonElement,path:string,body:unknown)=>{
  button.disabled=true;
  try{await request(path,signal,body);if(!signal.aborted)refresh();}
  catch(error){if(!signal.aborted)onError(error);}
  finally{if(button.isConnected)button.disabled=false;}
 };
 const all=document.querySelector<HTMLButtonElement>('#notifications-read-all');
 if(all){all.disabled=page.unread_count===0;all.addEventListener('click',()=>void mark(all,'/notifications/read-all',{through_sequence:page.head_sequence}),{signal});}
 document.querySelectorAll<HTMLButtonElement>('[data-notification-read]').forEach(button=>button.addEventListener('click',()=>void mark(button,'/notifications/'+button.dataset.notificationRead+'/read',{}),{signal}));
 document.querySelector<HTMLInputElement>('[data-notification-unread]')?.addEventListener('change',event=>navigate('/options/notifications'+((event.currentTarget as HTMLInputElement).checked?'?unread_only=true':'')),{signal});
}
