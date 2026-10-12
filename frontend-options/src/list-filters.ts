import {downloadCsv} from './api';

const input=(name:string,label:string,type='text',placeholder='')=>`<label>${label}<input name="${name}" type="${type}" ${type==='number'?'min="1" step="1"':''} placeholder="${placeholder}"></label>`;
const select=(name:string,label:string,choices:[string,string][])=>`<label>${label}<select name="${name}"><option value="">全部</option>${choices.map(([value,text])=>`<option value="${value}">${text}</option>`).join('')}</select></label>`;

export function listFilters(section:string,formId='filters'){
  const research=section==='research-batches';
  const date=['execution-lifecycle','execution-deliveries'].includes(section)?'发生日期（时间戳按 UTC）':section==='execution-fills'?'成交日期（UTC）':section.startsWith('execution-')?'轮次交易日（纽约）':['baskets','inbox','templates'].includes(section)||research?'创建日期（UTC）':section==='audit'?'事件日期（UTC）':section==='calendar'?'计划交易日 / 到期日':'交易日（纽约）';
  return `<form id="${formId}" class="filters list-filters">
    ${select('underlying','标的',[['SPY','SPY'],['QQQ','QQQ']])}
    ${select('environment','环境',[['PAPER','PAPER'],['LIVE','LIVE']])}
    ${input('account_id','账户','text','账户 ID')}
    ${research?select('state','批次状态',[['PENDING','待传输'],['SENDING','传输处理中'],['ACKED','Studio 已确认'],['SUPPRESSED','已停止传输'],['CONFLICT','内容冲突'],['QUARANTINED','已隔离待核对']]):section==='execution-fills'?select('status','成交状态',[['FILLED','有效成交'],['BUST','已撤销成交']]):section==='execution-lifecycle'?select('status','归属状态',[['ATTRIBUTED','归属有效'],['REVIEW_REQUIRED','需交割复核'],['REVERSED','已撤销归属']]):section==='execution-reconciliation'?input('status','缺口类型','text','例如 POSITION_DIFF'):['execution-lots','execution-deliveries'].includes(section)?select('status',section==='execution-deliveries'?'交割状态':'持仓状态',[['OPEN','有剩余数量'],['CLOSED','剩余数量为零']]):input('status',section==='audit'?'事件中保存的状态':'状态','text',section==='inbox'?'例如 RECEIVED':section==='execution-groups'?'例如 FILLED':section==='rounds'||section==='orders'||section==='health'?'例如 OPEN_ACCEPTED':'例如 READY')}
    ${section==='calendar'?select('kind','事件类型',[['ACTION','计划动作'],['EXPIRY','合约到期']]):''}
    ${section==='templates'?select('kind','模板类型',[['PRICING','定价'],['TIMING','时序'],['EXIT','退出']]):''}
    ${section==='audit'?input('event_type','事件类型','text','例如 round.state'):''}
    <button>查询</button><button type="button" data-list-export title="导出当前已查询条件的全部结果">导出 CSV</button>
    <details class="filter-advanced"><summary>更多筛选</summary><div class="filters">
      ${input('from_date',date+'起','date')}${input('to_date',date+'止','date')}
      ${select('broker','券商',[['ALPACA','Alpaca'],['IBKR','IBKR']])}
      ${input('basket_id','交易组合','text','组合 ID')}${input('plan_id','计划 ID')}
      ${input('plan_version','计划版本','number')}${input('template_id','模板 ID','text','例如 T01 或 CUSTOM')}
      ${input('template_version','模板版本','number')}
      ${research?input('round_id','轮次 ID'):''}
      ${section==='audit'?input('aggregate_id','对象 ID','text','组合、轮次或操作 ID'):''}
    </div>${section==='audit'?'<p class="section-note">计划和模板筛选匹配事件关联的固定版本；未关联计划的事件不匹配。</p>':section==='inbox'?'<p class="section-note">账户和券商筛选匹配本地复核绑定；计划和模板筛选匹配已接受方案的当前本地计划或草案。</p>':''}</details>
  </form>`;
}

export function bindListFilters(section:string,signal:AbortSignal,onError:(error:unknown)=>void){
  if(!['inbox','baskets','rounds','orders','calendar','audit','health','templates'].includes(section))return;
  const form=document.querySelector<HTMLFormElement>('#filters');if(!form)return;
  const search=new URLSearchParams(location.search);
  for(const field of form.querySelectorAll<HTMLInputElement|HTMLSelectElement>('[name]')){
    field.value=search.get(field.name)||'';
    if(field.value && field.closest('.filter-advanced'))form.querySelector<HTMLDetailsElement>('.filter-advanced')!.open=true;
  }
  form.querySelector<HTMLButtonElement>('[data-list-export]')?.addEventListener('click',async event=>{
    const button=event.currentTarget as HTMLButtonElement;
    const search=new URLSearchParams(location.search);search.delete('cursor');search.delete('limit');
    const kind=section==='inbox'?'imports':section==='orders'||section==='health'?'rounds':section==='templates'?'templates/installed':section;
    button.disabled=true;
    try{await downloadCsv('/'+kind+'/export','options-'+kind+'.csv',search,signal);}
    catch(error){if(!signal.aborted)onError(error);}
    finally{if(button.isConnected)button.disabled=false;}
  },{signal});
}
