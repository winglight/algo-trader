import {request} from './api';
type Row=Record<string,unknown>;
const row=(value:unknown):Row=>value&&typeof value==='object'?value as Row:{};
const rows=(value:unknown):Row[]=>Array.isArray(value)?value.map(row):[];

export function installedTemplates(value:Row,esc:(value:unknown)=>string){
  return `<section class="card pad"><div class="card-title"><h2>本地已安装规则版本</h2><label class="button">安装签名模板<input id="install-template-file" type="file" accept="application/json,.json" hidden></label></div><p id="template-install-result" role="status"></p><p class="section-note">已确认计划保留原版本与内容摘要。云端发布新版本不会自动替换本地计划或持仓。账户、环境、组合和计划筛选匹配已确认计划的固定引用；日期为签名模板安装 UTC 日期，内置 T01 的日期未知。</p>
    ${rows(value.items).length?`<div class="table-wrap"><table class="installed-template-table"><thead><tr><th>规则 / 版本</th><th>类型 / 算法</th><th>来源 / 状态</th><th>计划引用</th><th></th></tr></thead><tbody>${rows(value.items).map(item=>{
      const search=new URLSearchParams({template_id:String(item.template_id),template_version:String(item.version)}),references=row(item.references);
      return `<tr><td><b>${esc(item.template_id)} · v${esc(item.version)}</b><small>${esc(item.name)}</small></td><td>${esc(item.kind)}<small>${esc(item.algorithm)}</small></td><td>${item.source==='SIGNED_PACKAGE'?'签名模板包':'本地发布版本'}<small>${item.status==='INSTALLED'?'已安装':esc(item.status)}${item.certification==='RESEARCH_ONLY'?' · 研究发布':''}</small></td><td>${esc(references.confirmed_versions)} 个确认版本<small><a data-nav href="/options/baskets?${search}">${esc(references.current_baskets)} 个当前组合 →</a></small><a data-nav href="/options/performance?environment=PAPER&view=rounds&${search}">查看 PAPER 实际轮次 →</a></td><td><button type="button" data-installed-template="${esc(item.template_id)}" data-version="${esc(item.version)}">查看定义</button></td></tr>`;}).join('')}</tbody></table></div>`:'<p class="section-note">当前没有已安装版本。</p>'}<footer><span>读取于 ${esc(value.as_of)} UTC</span>${value.next_cursor?'<button id="next">下一页</button>':''}</footer></section><section id="installed-template-detail" class="card pad" hidden></section>`;
}

export function bindInstalledTemplates(signal:AbortSignal,esc:(value:unknown)=>string,onError:(error:unknown)=>void,refresh?:()=>Promise<void>){
  const panel=document.querySelector<HTMLElement>('#installed-template-detail');if(!panel)return;
  let controller=new AbortController();signal.addEventListener('abort',()=>controller.abort(),{once:true});
  document.querySelector<HTMLInputElement>('#install-template-file')?.addEventListener('change',async event=>{
    const input=event.target as HTMLInputElement,file=input.files?.[0];if(!file)return;
    input.disabled=true;
    try{
      if(file.size>1024*1024)throw new Error('模板文件不能超过 1 MiB。');
      const envelope=JSON.parse(await file.text());if(signal.aborted)return;
      const result=await request<Row>('/templates/install',signal,{envelope});if(signal.aborted)return;
      await refresh?.();
      const status=document.querySelector('#template-install-result');if(status)status.textContent=`已安装 ${result.template_id} v${result.version}。已确认计划保留原版本。`;
    }catch(error){if(!signal.aborted)onError(error);}finally{input.disabled=false;input.value='';}
  },{signal});
  document.querySelectorAll<HTMLButtonElement>('[data-installed-template]').forEach(button=>button.addEventListener('click',async()=>{
    controller.abort();controller=new AbortController();const localSignal=controller.signal;
    button.disabled=true;
    try{
      const value=await request<Row>('/templates/installed/'+encodeURIComponent(button.dataset.installedTemplate!)+'/'+encodeURIComponent(button.dataset.version!),localSignal);
      if(localSignal.aborted||signal.aborted)return;
      panel.hidden=false;panel.innerHTML=`<div class="card-title"><h3>${esc(value.template_id)} · v${esc(value.version)} 定义</h3><button type="button" id="installed-template-close">收起</button></div>
        <dl class="plan-facts"><div><dt>内容摘要</dt><dd class="mono">${esc(value.content_hash)}</dd></div><div><dt>作用</dt><dd>应用到下一版执行草案；仍需估价、预检、确认及单独开始。</dd></div></dl>
        <p class="section-note">必需输入：${Array.isArray(value.required_inputs)?value.required_inputs.map(esc).join(' / '):'—'}</p><pre class="audit-json">${esc(JSON.stringify(value.definition,null,2))}</pre>`;
      panel.querySelector('#installed-template-close')?.addEventListener('click',()=>{controller.abort();panel.hidden=true;});
    }catch(error){if(!localSignal.aborted&&!signal.aborted)onError(error);}
    finally{if(button.isConnected)button.disabled=false;}
  },{signal}));
}
