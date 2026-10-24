import {basketDisplayName,basketDisplayIcons} from './basket-display';
import {ApiError,request,downloadCsv} from './api';
import {listFilters} from './list-filters';
type Row=Record<string,unknown>;
const row=(value:unknown):Row=>value&&typeof value==='object'?value as Row:{};
const rows=(value:unknown):Row[]=>Array.isArray(value)?value.map(row):[];
const scopes:Record<string,string>={ROUND_FACTS:'轮次事实与实际逐腿成交',FEES:'实际费用及后续修订',EXECUTION_QUALITY:'执行质量与人工干预'};
const states:Record<string,string>={PENDING:'待传输',SENDING:'传输处理中',ACKED:'Studio 已确认',SUPPRESSED:'已停止传输',CONFLICT:'内容冲突',QUARANTINED:'已隔离待核对'};
export function settingsUnavailable(error:ApiError,esc:(value:unknown)=>string){return `<div class="empty"><h2>${error.code==='RESEARCH_OWNER_REQUIRED'?'当前用户不是此配对的所有者':'尚未配置 Studio 配对'}</h2><p>研究上传保持不可用。本地成交、绩效和已有保护继续独立运行。</p><p>${esc(error.message)}</p><a data-nav href="/options/health">查看运行健康 →</a></div>`;}
export function settingsPage(value:Row,esc:(value:unknown)=>string){
  if(value.available===false&&row(value.pairing).connection_status==='UNCONFIGURED')return `<section class="card pad"><h3>Studio 研究同步尚未连接</h3><p>研究上传未启用。连接 Studio 并明确同意上传范围后，才能同步研究事实。</p><p class="section-note">可以继续使用本地组合、账户限额、成交和绩效功能。</p><a data-nav href="/options/inbox">查看导入收件箱 →</a></section>`;
  const consent=row(value.consent),ack=row(value.delivery_ack),pairing=row(value.pairing),enabled=consent.enabled===true;
  const confirmed=value.delivery_ack&&ack.revision===value.resource_version&&['ACCEPTED','DUPLICATE'].includes(String(ack.status));
  const fact=(label:string,item:unknown)=>`<div><dt>${label}</dt><dd>${esc(item)}</dd></div>`;
  return `<div class="workspace-grid research-settings"><section class="card pad"><div class="card-title"><h3>最小化数据同意</h3><button type="button" id="research-fields-open">上传哪些字段 ?</button></div><form id="research-consent-form"><label class="check"><input id="research-enabled" type="checkbox" ${enabled?'checked':''}><b>允许向当前配对 Studio 上传研究事实</b></label><p class="section-note">范围为本地已接受的 Studio 组合及其已有交易事实，不上传券商凭据、真实账户号、完整资金或其他策略持仓。</p><fieldset class="research-scopes"><legend>批准上传的内容</legend>${Object.entries(scopes).map(([key,label])=>`<label class="check"><input type="checkbox" name="research_scope" value="${key}" ${Array.isArray(consent.scopes)&&consent.scopes.includes(key)?'checked':''}>${label}</label>`).join('')}</fieldset><p class="notice">默认关闭。关闭会停止新研究事件及旧版本未传输项；已在途请求仍可能收到原批次 ACK。已有交易事实和 Studio 已接收数据继续保留，删除需另行处理。</p><div class="research-buttons"><button class="primary">保存同意设置</button><button id="research-withdraw" type="button" ${enabled?'':'disabled'}>停止研究上传</button></div></form><div id="consent-result" role="status"></div></section>
    <section class="card pad"><h3>当前配对与确认状态</h3><dl class="plan-facts">${fact('交易环境',pairing.environment)}${fact('本地实例',pairing.instance_id)}${fact('本地同意',enabled?'已同意上传':value.consent?'已停止':'默认关闭')}${fact('同意版本',value.resource_version)}${fact('Studio 确认',confirmed?'已确认当前版本':value.delivery_ack?'冲突或版本不匹配':value.consent?'等待确认':'尚未设置')}${fact('待批次 ACK',value.pending_count)}${fact('读取时刻 UTC',value.as_of)}</dl>${value.last_error?`<p class="notice error">${esc(value.last_error)}</p>`:''}<p class="section-note">连接可用性：未探测。保存成功仅表示本地设置已持久化；具体批次只有收到匹配 ACK 才标为已确认。</p><button id="research-batches-open">查看研究批次</button></section></div><section id="research-batches" class="card pad" hidden></section><dialog id="research-fields-dialog" class="proposal-dialog" aria-labelledby="research-fields-title"><header><h2 id="research-fields-title">同意前了解最小化字段</h2><button type="button" data-close-research-fields aria-label="关闭字段介绍">×</button></header><p>这是字段说明，不读取或生成上传样本，也不改变当前同意。只涵盖已接受的 Studio 组合。</p><dl class="plan-facts"><div><dt>轮次事实与实际逐腿成交</dt><dd>本地实例与环境、选择/轮次 ID、计划 hash、样本修订、开平仓时点和状态、实际现金流；逐腿原生成交身份、合约 ID、方向、数量、价格、乘数、成交时点与冲正。涉及行权/指派/股票退出时，包含对应归属事实和现金流。</dd></div><div><dt>费用（单独批准）</dt><dd>逐笔费用及修订、费用状态；缺少或暂计费用不会转为最终净收益。</dd></div><div><dt>执行质量与人工干预（单独批准）</dt><dd>已成功的人工平仓、止损收紧和恢复操作的事件 ID、类别、时点与原因；未批准时不上传。</dd></div><div><dt>传输核对</dt><dd>批次 ID、摘要、同意版本及样本引用 hash，用于匹配接收 ACK；不把发送中当作接收成功。</dd></div></dl><p class="notice">不上传券商凭据、真实账户号、完整资金或其他策略持仓。当前设置以同意表单为准；关闭不会删除已接收记录。</p><footer><button type="button" data-close-research-fields>返回同意设置</button></footer></dialog>`;
}
export function bindSettings(value:Row,signal:AbortSignal,esc:(value:unknown)=>string,reload:()=>Promise<void>,onError:(error:unknown)=>void,onDirty:()=>void){
  if(value.available===false)return;
  const form=document.querySelector<HTMLFormElement>('#research-consent-form')!,enabled=form.querySelector<HTMLInputElement>('#research-enabled')!,withdraw=form.querySelector<HTMLButtonElement>('#research-withdraw')!;
  const fieldsDialog=document.querySelector<HTMLDialogElement>('#research-fields-dialog')!;
  document.querySelector('#research-fields-open')?.addEventListener('click',()=>fieldsDialog.showModal(),{signal});
  fieldsDialog.querySelectorAll('[data-close-research-fields]').forEach(button=>button.addEventListener('click',()=>fieldsDialog.close(),{signal}));
  signal.addEventListener('abort',()=>fieldsDialog.close(),{once:true});
  let busy=false,batchesController=new AbortController();
  signal.addEventListener('abort',()=>batchesController.abort(),{once:true});
  const updateScopes=()=>{for(const field of form.querySelectorAll<HTMLInputElement>('[name="research_scope"]')){field.disabled=!enabled.checked || busy;if(enabled.checked&&field.value==='ROUND_FACTS'){field.checked=true;field.disabled=true;}}};
  updateScopes();form.addEventListener('change',()=>{onDirty();updateScopes();});
  const save=async(stop:boolean)=>{if(busy||signal.aborted)return;
    const selected=stop||!enabled.checked?[]:Array.from(form.querySelectorAll<HTMLInputElement>('[name="research_scope"]:checked')).map(input=>input.value);
    const body={expected_version:value.resource_version,enabled:!stop&&enabled.checked,scopes:selected};busy=true;
    const controls=Array.from(form.querySelectorAll<HTMLInputElement|HTMLButtonElement>('input,button'));
    const previous=controls.map(input=>input.disabled);controls.forEach(input=>input.disabled=true);
    try{await request('/consent',signal,body);if(!signal.aborted)await reload();}
    catch(error){if(!signal.aborted)onError(error instanceof ApiError&&error.status===409?new Error('同意版本已变化，已保留当前选择，请刷新后核对。'):error);}
    finally{busy=false;if(!signal.aborted){controls.forEach((input,i)=>input.disabled=previous[i]);withdraw.disabled=row(value.consent).enabled!==true;updateScopes();}}
  };
  form.addEventListener('submit',event=>{event.preventDefault();void save(false);});withdraw.addEventListener('click',()=>void save(true));
  const panel=document.querySelector<HTMLElement>('#research-batches')!;
  const bindClose=()=>panel.querySelector('#research-batches-close')?.addEventListener('click',()=>{batchesController.abort();panel.hidden=true;});
  let filters=new URLSearchParams(),cursor:string|undefined;
  const loadBatches=async()=>{batchesController.abort();batchesController=new AbortController();const localSignal=batchesController.signal;
    panel.hidden=false;panel.innerHTML='<div class="card-title"><h3>研究批次</h3><button id="research-batches-close">收起</button></div><p>正在读取研究批次…</p>';bindClose();
    const search=new URLSearchParams(filters);search.set('limit','50');if(cursor)search.set('cursor',cursor);
    try{const page=await request<Row>('/research/batches?'+search,localSignal);if(localSignal.aborted||signal.aborted)return;
      panel.innerHTML=`<div class="card-title"><h3>当前配对的研究批次 · ${esc(page.environment)}</h3><button id="research-batches-close">收起</button></div>${listFilters('research-batches','research-batch-filters')}${rows(page.items).length?`<div class="table-wrap"><table><thead><tr><th>轮次 / 修订</th><th>同意版本</th><th>状态</th><th>创建 UTC</th><th>错误 / 查看</th></tr></thead><tbody>${rows(page.items).map(item=>`<tr><td><a data-nav href="/options/rounds/${encodeURIComponent(String(item.round_id))}">${esc(basketDisplayName(item))}${basketDisplayIcons(item)}</a>${item.round_no?`<small>第 ${esc(item.round_no)} 轮</small>`:''}<small>研究修订 ${esc(item.revision)}</small></td><td>${esc(item.consent_revision)}</td><td>${states[String(item.state)]||esc(item.state)}</td><td>${esc(item.created_at)}</td><td>${esc(item.last_error??'—')}<small><button data-detail="${esc(item.batch_id)}" data-path="research/batches">查看批次</button></small></td></tr>`).join('')}</tbody></table></div>`:'<p class="section-note">没有匹配的研究批次。未同意或尚无实际成交时，不生成上传样本。</p>'}<footer><span>读取于 ${esc(page.as_of)}</span>${page.next_cursor?'<button id="research-batches-next">下一页</button>':''}</footer>`;
      bindClose();
      const filterForm=panel.querySelector<HTMLFormElement>('#research-batch-filters')!;
      for(const field of filterForm.querySelectorAll<HTMLInputElement|HTMLSelectElement>('[name]')){
        field.value=filters.get(field.name)||'';
        if(field.value&&field.closest('.filter-advanced'))filterForm.querySelector<HTMLDetailsElement>('.filter-advanced')!.open=true;
      }
      filterForm.addEventListener('submit',event=>{event.preventDefault();filters=new URLSearchParams();for(const[key,value]of new FormData(filterForm))if(value)filters.set(key,String(value));cursor=undefined;void loadBatches();});
      filterForm.querySelector<HTMLButtonElement>('[data-list-export]')!.addEventListener('click',async event=>{
        const button=event.currentTarget as HTMLButtonElement;button.disabled=true;
        try{await downloadCsv('/research/batches/export','options-research-batches.csv',new URLSearchParams(filters),localSignal);}
        catch(error){if(!localSignal.aborted&&!signal.aborted)onError(error);}
        finally{if(button.isConnected)button.disabled=false;}
      });
      panel.querySelector('#research-batches-next')?.addEventListener('click',()=>{cursor=String(page.next_cursor);void loadBatches();});
    }catch(error){if(!localSignal.aborted&&!signal.aborted){panel.innerHTML='<div class="card-title"><h3>研究批次</h3><button id="research-batches-close">收起</button></div><p>暂时无法读取研究批次，请重新打开。</p>';bindClose();onError(error);}}
  };
  document.querySelector('#research-batches-open')?.addEventListener('click',()=>{cursor=undefined;void loadBatches();});
}
export function researchBatchDetail(value:Row,esc:(value:unknown)=>string){const batch=row(value.batch),ack=row(value.ack);
  return `<section class="card pad"><h2>研究批次详情</h2><dl class="plan-facts"><div><dt>传输状态</dt><dd>${states[String(value.state)]||esc(value.state)}</dd></div><div><dt>同意版本</dt><dd>${esc(value.consent_revision)}</dd></div><div><dt>研究修订</dt><dd>${esc(value.revision)}</dd></div><div><dt>匹配 ACK</dt><dd>${value.ack?'已收到':'尚未收到'}</dd></div></dl>${value.last_error?`<p class="notice error">${esc(value.last_error)}</p>`:''}<a data-nav href="/options/rounds/${encodeURIComponent(String(value.round_id))}">核对对应交易轮次 →</a>
    ${rows(ack.results).map(item=>`<p class="notice">Studio 结果：${esc(item.status)} · 接受修订 ${esc(item.accepted_revision)}</p>`).join('')}<details class="technical-details"><summary>实际研究字段与 ACK 内容</summary><p class="section-note">以下为本地持久化的原批次及匹配回执；冲突/隔离记录保留，不提供换 ID 重发。</p><pre class="audit-json">${esc(JSON.stringify({batch,ack:value.ack??null},null,2))}</pre></details></section>`;
}
