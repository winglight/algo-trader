import {templateLegIcons} from './option-leg-icons';
import {request} from './api';
type Row=Record<string,unknown>;
const row=(value:unknown):Row=>value&&typeof value==='object'?value as Row:{};
const descriptions:Record<string,[string,string]>={
 T01:['在可执行 Bid / Ask 边界内计算组合限价，并按原生净价步长取整。','需要完整、同步的逐腿报价；保存的参考价格不会随行情自动改写。'],
 T02:['以逐腿 Mid 汇总组合参考，加入明确的价格缓冲后等待被动限价成交。','等待可能没有成交；开仓截止时刻和本地风险检查仍然有效。'],
 T03:['标的达到明确阈值后，按已确认的模型价格与有效时段检查入场。','模型估值不等于可成交报价；阈值、目标时刻和模型证据必须完整。'],
 T04:['使用已完成的原生 K 线确认标的突破，再检查当前价格与入场条件。','未完成或未来 K 线不参与确认；报价和交易时段仍需在本地复核。'],
 T05:['从目标标的价格、IV 假设及最低净利润反推可接受的入场价格。','目标利润依赖条件假设；往返费用和退出价差上界必须明确。'],
 T06:['在明确的标的价格、时间与 IV 采样域内检查压力损失，再计算入场上限。','采样最低值不是全局最坏结果；缺失模型或压力预算时不能生成有效方案。'],
 T07:['入场后按固定价差跟随有利价格，逐步收紧退出触发线。','跟随止损只收紧；触发价不保证成交，逐腿和标的跟随保留初始组合风险底线。'],
 T08:['达到明确利润条件后采用保本或分段退出规则。','必须使用实际持仓、成交和费用证据；退出触发不保证实现保本利润。'],
 T09:['标的条件失效或到达明确时刻时触发退出。','退出条件与最后交易边界须明确；交易日历与实际持仓仍由本地复核。'],
 T10:['保留盘前 A / B 对照，并在开盘后用当前可执行报价重新复核。','盘前研究估值不能直接当作开盘成交价；旧报价不会绕过当前准入检查。'],
};
const inputNames:Record<string,string>={EXACT_CONTRACTS:'精确合约',EXECUTABLE_BID_ASK:'可执行 Bid / Ask',NATIVE_NET_TICK:'原生组合净价步长',ACCOUNT_PERMISSIONS:'账户交易权限',RISK_AND_CALENDAR:'风险限额与交易日历'};

export function templateHelpDialog(){return '<dialog class="proposal-dialog template-help-dialog" id="template-help-dialog" aria-labelledby="template-help-title"><header><h2 id="template-help-title">模板介绍</h2><button type="button" data-close-template-help aria-label="关闭模板介绍">×</button></header><div data-template-help-content></div><footer><span>查看介绍不会应用模板或更改计划。</span><button type="button" data-close-template-help>返回模板列表</button></footer></dialog>';}

export function bindTemplateHelp(root:HTMLElement,signal:AbortSignal,esc:(value:unknown)=>string){
 const dialog=root.querySelector<HTMLDialogElement>('#template-help-dialog');if(!dialog)return;
 const content=dialog.querySelector<HTMLElement>('[data-template-help-content]')!;
 let controller:AbortController|null=null,opener:HTMLButtonElement|null=null;
 const close=()=>{controller?.abort();dialog.close();opener?.focus();};
 dialog.querySelectorAll('[data-close-template-help]').forEach(button=>button.addEventListener('click',close,{signal}));
 dialog.addEventListener('cancel',()=>controller?.abort(),{signal});
 signal.addEventListener('abort',()=>{controller?.abort();dialog.close();},{once:true});
 root.addEventListener('click',event=>{
  const button=(event.target as Element).closest<HTMLButtonElement>('[data-template-help]');if(!button)return;
  opener=button;controller?.abort();controller=new AbortController();const local=controller.signal;
  dialog.querySelector('#template-help-title')!.textContent=button.dataset.templateHelp+' · v'+button.dataset.version;
  content.innerHTML='<p role="status">正在读取模板介绍…</p>';dialog.showModal();
  void request<Row>('/templates/installed/'+encodeURIComponent(button.dataset.templateHelp!)+'/'+encodeURIComponent(button.dataset.version!),local).then(value=>{
   if(local.aborted||signal.aborted)return;
   const definition=row(value.definition),code=String(value.template_id).replace(/^local-release:/,''),description=descriptions[code];
   dialog.querySelector('#template-help-title')!.innerHTML=esc(String(value.name||value.template_id)+' · v'+value.version)+templateLegIcons(value);
   content.innerHTML=`${description?`<section><h3>适用方式</h3><p>${esc(description[0])}</p><h3>条件与风险</h3><p>${esc(description[1])}</p></section>`:''}<dl class="plan-facts"><div><dt>固定版本</dt><dd>${esc(value.template_id)} · v${esc(value.version)}</dd></div><div><dt>算法</dt><dd>${esc(definition.algorithm||definition.algorithm_version||'—')}</dd></div><div><dt>内容摘要</dt><dd class="mono">${esc(value.content_hash)}</dd></div></dl><h3>必需输入</h3><p>${Array.isArray(value.required_inputs)?value.required_inputs.map(input=>esc(inputNames[String(input)]||input)).join(' / '):'以模板定义为准'}</p><details><summary>查看完整版本定义</summary><pre class="audit-json">${esc(JSON.stringify(value.definition,null,2))}</pre></details><p class="section-note">已确认计划保留原版本。应用到草案后仍需估价、预检和确认，开始为独立操作。</p>`;
  }).catch(()=>{if(!local.aborted&&!signal.aborted)content.innerHTML='<p role="alert">模板介绍暂时无法读取。返回列表后可重新打开。</p>';});
 },{signal});
}
