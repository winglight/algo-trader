import {optionLegIcons} from './option-leg-icons';
import {archiveSnapshotContent} from './workspace-archive';
type Row=Record<string,any>;
type Escape=(value:unknown)=>string;

/** Historical retained facts only: no workspace market, editor or trading bindings. */
export function archivePreview(item:Row,esc:Escape){
  return `<section class="card pad"><div class="card-title"><h2>原组合归档（只读）${optionLegIcons(item.plan?.spec?.legs)}</h2><span class="badge">${esc(item.status)}</span></div><p class="section-note">读取本组合留存的原确认计划与参考来源；历史执行代次不代表当前账户可入场，不重新订阅行情或重估。</p><p class="mono">${esc(item.basket_id)}</p><div class="toolbar"><button type="button" id="archive-preview-open">查看原分析与确认快照</button><a class="button" data-nav href="/options/performance?basket_id=${encodeURIComponent(item.basket_id)}&environment=${encodeURIComponent(item.execution_target.environment)}&view=rounds">查看本组合实际轮次绩效${optionLegIcons(item.plan?.spec?.legs,{compact:true,focusable:false})} →</a></div><dialog id="archive-preview-dialog" class="proposal-dialog" aria-labelledby="archive-preview-title"><header><h2 id="archive-preview-title">原始分析与确认快照（只读）${optionLegIcons(item.plan?.spec?.legs)}</h2><button type="button" data-close-preview aria-label="关闭确认快照">×</button></header>${archiveSnapshotContent(item,esc)}<footer><button type="button" data-close-preview>返回归档</button></footer></dialog></section>`;
}

export function bindArchivePreview(root:HTMLElement,signal:AbortSignal){
  const button=root.querySelector<HTMLButtonElement>('#archive-preview-open')!,dialog=root.querySelector<HTMLDialogElement>('#archive-preview-dialog')!;
  button.addEventListener('click',()=>dialog.showModal(),{signal});
  dialog.querySelectorAll('[data-close-preview]').forEach(close=>close.addEventListener('click',()=>{dialog.close();button.focus();},{signal}));
  signal.addEventListener('abort',()=>dialog.remove(),{once:true});
}
