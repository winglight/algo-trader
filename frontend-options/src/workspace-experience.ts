import {request, sessionSubject} from './api';
import {preparePlanComposer} from './plan-composer';
import {workspaceSpec, basketPerformanceQuery} from './workspace-model';
import {basketDisplayName as workspaceName} from './basket-display';
import {marketMarkup, bindMarket} from './market-workspace';
import {roundActions, bindRoundActions} from './round-actions';
import './workspace-experience.css';

type Row = Record<string, any>;
type Escape = (value: unknown) => string;
type View = 'prepare' | 'trade' | 'records';
type Layout = 'single' | 'two' | 'stack' | 'four';
const layouts: Record<Layout, string> = {single:'单组合', two:'左右双组合', stack:'上下双组合', four:'四组合'};
const object = (value: unknown): Row => value && typeof value === 'object' ? value as Row : {};
const display = (value: unknown) => value === undefined || value === null || value === '' ? '待设置' : String(value);
const count = (layout: Layout) => layout === 'four' ? 4 : layout === 'single' ? 1 : 2;

const priceIntentKey = (basketId: string) => 'ati.options.plan-price-intent:'+JSON.stringify([sessionSubject(),basketId]);

/** Carry an unsaved chart edit between windows; never replay a trading command. */
export function consumeWorkspacePriceIntent(panel: HTMLElement, item: Row) {
  let pending: Row;
  try {const key=priceIntentKey(item.basket_id), raw=sessionStorage.getItem(key);sessionStorage.removeItem(key);if(!raw)return;pending=JSON.parse(raw);}catch{return;}
  const output=panel.querySelector<HTMLElement>('#plan-result');
  const detail=object(pending.edit),spec=workspaceSpec(item);
  const stale=pending.resourceVersion!==item.resource_version || pending.planVersion!==spec.plan_version || Date.now()-pending.at>600000 || !Number.isFinite(pending.at);
  if(stale){if(output)output.textContent='组合版本已变化，未套用之前的拖动价格；请按最新计划重新核对。';return;}
  const fields:Record<string,string>={entry:detail.legId?'leg-entry':'order_policy.entry_signed_limit',stop:detail.legId?'leg-stop':'exit_policy.initial_stop_value',take_profit:detail.legId?'leg-take_profit':'exit_policy.take_profit_value'};
  const name=fields[detail.kind];
  if(detail.scope!=='plan' || !name || !/^-?\d+(?:\.\d+)?$/.test(String(detail.value)) || !Number.isFinite(Number(detail.value)) || detail.legId&&Number(detail.value)<=0)return;
  const card=detail.legId?Array.from(panel.querySelectorAll<HTMLElement>('[data-leg]')).find(el=>el.dataset.leg===detail.legId):panel;
  const input=card?.querySelector<HTMLInputElement>(`[name="${name}"]`);
  if(!input){if(output)output.textContent='该价格不属于当前可编辑计划，请在逐腿价格区重新设定。';return;}
  input.value=String(detail.value);input.dispatchEvent(new Event('input',{bubbles:true}));
  panel.querySelector('#plan-actions')?.dispatchEvent(new CustomEvent('workspace-edit-plan'));input.focus();
  if(output)output.textContent='已带入图上拖动的价格。尚未保存，请核对逐腿价格后提交计划。';
}

function compactMarketPresentation(root: HTMLElement, basketId: string) {
  const heading=root.querySelector('.market-chart-heading'),layout=heading?.querySelector('label'),toolbar=root.querySelector('.market-toolbar');
  if(!toolbar)return;
  if(layout)toolbar.prepend(layout);heading?.remove();
  const options=document.createElement('details');options.className='market-display-options';options.innerHTML='<summary>行情设置</summary><div class="market-display-fields"></div>';
  const fields=options.querySelector('div')!;
  [...toolbar.children].filter(el=>el.id!=='market-status'&&!el.querySelector('#market-timeframe')&&!el.hasAttribute('data-chart-reset')).forEach(el=>fields.append(el));
  const history=root.querySelector('#market-window');if(history)fields.append(history);
  const picker=document.createElement('label');picker.className='market-chart-picker';picker.innerHTML='查看 <select aria-label="当前显示图表"><option value="all">全部图表</option></select>';
  const select=picker.querySelector('select')!,charts=Array.from(root.querySelectorAll<HTMLElement>('.workspace-chart'));
  for(const chart of charts){const option=document.createElement('option');option.value=chart.id;option.textContent=chart.id==='market-underlying'?'底层 K 线':chart.id==='market-net'?'组合净价（本会话）':chart.querySelector('h3')!.textContent;select.append(option);}
  const preferenceKey='ati.options.chart-choice:'+JSON.stringify([sessionSubject(),basketId]);
  let chosen:string|undefined,multi=false,preferred='market-underlying';
  const historyNotice=document.createElement('small');historyNotice.className='section-note';historyNotice.dataset.chartHistoryNote='';historyNotice.textContent='正在读取历史 K 线；组合净价只记录本会话报价。';
  try {const saved=localStorage.getItem(preferenceKey);if(saved && Array.from(select.options).some(option=>option.value===saved))chosen=saved;}catch{}
  const apply=()=>{select.value=chosen??(multi?preferred:'all');charts.forEach(chart=>chart.hidden=select.value!=='all'&&chart.id!==select.value);};
  select.addEventListener('change',()=>{chosen=select.value;try{localStorage.setItem(preferenceKey,chosen);}catch{}apply();});
  root.addEventListener('market-chart-mode',event=>{multi=!!(event as CustomEvent).detail.multi;apply();});
  root.addEventListener('market-history-ready',event=>{
    const detail=(event as CustomEvent<{contracts:string[];underlying:boolean;failed?:boolean}>).detail;
    const leg=charts.find(chart=>chart.dataset.marketLeg && detail.contracts.includes(chart.dataset.marketLeg));
    preferred=leg?.id??'market-underlying';
    historyNotice.textContent=detail.failed?'历史 K 线读取失败，请在行情设置中查看原因。':!leg&&!detail.underlying?'该时段暂无逐腿或底层历史 K 线；组合净价仅保留本会话报价。':'';apply();
  });
  apply();
  toolbar.prepend(picker,options);toolbar.append(historyNotice);
}

function setBoardChartMode(root: HTMLElement, multi: boolean) {
  const select=root.querySelector<HTMLSelectElement>('.market-chart-picker select');
  if(select)root.dispatchEvent(new CustomEvent('market-chart-mode',{detail:{multi}}));
}

function arrangeDialogFields(settings: HTMLElement) {
  const group=(fields:Element[])=>{if(!fields.length)return;const grid=document.createElement('div');grid.className='form-grid';fields[0].before(grid);fields.forEach(field=>grid.append(field));};
  const research=settings.querySelector('#research-inputs');
  if(research){const labels=Array.from(research.querySelectorAll(':scope > label,:scope > .form-grid > label'));group(labels);research.querySelectorAll(':scope > .form-grid:empty').forEach(el=>el.remove());}
  settings.querySelectorAll('#preferences details').forEach(details=>group(Array.from(details.querySelectorAll(':scope > label'))));
  settings.querySelectorAll('.valuation-exit,#trailing-fields,#underlying-trailing').forEach(parent=>group(Array.from(parent.querySelectorAll(':scope > label'))));
  settings.querySelectorAll('.draft-price-card').forEach(card=>{const reason=card.querySelector('[data-manual-field]');if(reason)card.querySelector('.priceinputs')?.append(reason);});
}

/** Relocate the existing controls, rather than replacing their business contracts. */
export function prepareWorkspaceExperience(panel: HTMLElement, item: Row, signal: AbortSignal, esc: Escape) {
  const workspace = panel.querySelector<HTMLElement>('#plan-actions');
  if (!workspace || workspace.dataset.experience === 'v2') return;
  const editor = workspace.querySelector<HTMLElement>('.plan-editor');
  const settings = workspace.querySelector<HTMLDialogElement>('#trade-settings');
  const market = workspace.querySelector<HTMLElement>('#workspace-market');
  if (!editor || !settings || !market) return;
  workspace.dataset.experience = 'v2';
  workspace.classList.add('workspace-modern');
  const plan = object(item.plan), spec = workspaceSpec(item), running = item.status === 'RUNNING';
  const draft = object(item.draft), unconfirmed = !plan.spec || draft.spec && draft.spec.plan_version !== plan.version;
  const originalSummary = workspace.querySelector<HTMLElement>('#workspace-plan')!;
  const start = workspace.querySelector<HTMLElement>('.plan-start-actions');
  const schedule = workspace.querySelector<HTMLElement>('.plan-schedule');
  const overview = workspace.querySelector<HTMLElement>('.workspace-overview');
  const origin = workspace.querySelector<HTMLElement>('.workspace-origin');
  const result = workspace.querySelector<HTMLElement>('#plan-result');

  // Extract settings before moving its parent form, avoiding nested/cyclic forms.
  settings.remove();
  const parameters = document.createElement('section');
  parameters.dataset.planTabPanel = 'parameters';
  [...settings.children].filter(el => !['HEADER','FOOTER'].includes(el.tagName)).forEach(el => parameters.append(el));
  settings.replaceChildren();
  settings.classList.add('unified-plan-dialog');
  settings.setAttribute('aria-labelledby', 'unified-plan-title');
  settings.innerHTML = `<header><div><small>${esc(workspaceName(item))} · 价格、算法与执行参数</small><h2 id="unified-plan-title">编辑交易计划</h2></div><button type="button" data-close-settings aria-label="关闭交易计划">×</button></header><nav class="plan-dialog-tabs" aria-label="计划编辑步骤"><button type="button" data-plan-tab="prices">1 价格与退出算法</button><button type="button" data-plan-tab="parameters">2 交易参数</button><button type="button" data-check-prices>3 预检与确认</button></nav>${running?'<p class="notice">保存设置时会提交本轮可用的价格修改操作；委托与持仓的实际变化以执行回执为准。</p>':''}<div class="unified-plan-content"></div><footer><span data-plan-save-status>保存后即可开始交易，也可在交易中继续修改。</span><button type="submit" form="preferences">保存设置</button></footer>`;
  const prices = document.createElement('section');
  prices.dataset.planTabPanel = 'prices';
  prices.className = 'unified-price-panels';
  editor.remove();
  editor.classList.remove('workspace-pane','card','pad');
  if (editor instanceof HTMLDetailsElement) editor.open = true;
  editor.querySelector(':scope > summary')?.remove();
  editor.querySelector(':scope > .workspace-panelhead')?.remove();
  editor.querySelector('.editor-toolbar')?.remove();
  editor.querySelectorAll<HTMLButtonElement>('button').forEach(button => {
    if (button.textContent?.trim() === '保存交易参数') button.remove();
  });
  const form = editor.querySelector<HTMLFormElement>('#preferences')!;
  form.hidden = false;
  // The old first two standalone fields become a real two-column group.
  const algorithmFields = document.createElement('div'); algorithmFields.className = 'form-grid algorithm-fields';
  [...form.children].filter(el => el.tagName === 'LABEL').forEach(el => algorithmFields.append(el));
  form.prepend(algorithmFields);
  prices.append(editor);
  if (unconfirmed) {
    originalSummary.remove(); originalSummary.classList.remove('workspace-pane');
    originalSummary.querySelector('[data-check-prices]')?.remove();
    originalSummary.querySelector('.workspace-panelhead')?.remove();
    prices.append(originalSummary);
  }
  for (const dialog of [...editor.querySelectorAll<HTMLDialogElement>('dialog')]) workspace.append(dialog);
  settings.querySelector('.unified-plan-content')!.append(prices, parameters);
  workspace.append(settings);
  arrangeDialogFields(settings);

  const shell = document.createElement('div'); shell.className = 'workspace-stage-shell';
  shell.innerHTML = `<nav class="workspace-view-tabs" aria-label="组合工作区"><button type="button" data-workspace-view="prepare">交易准备</button><button type="button" data-workspace-view="trade">行情交易台</button><button type="button" data-workspace-view="records">交易记录</button><span class="workspace-context-actions"><button type="button" data-open-plan>编辑计划</button><button type="button" data-open-facts>持仓与执行详情</button></span></nav><section data-workspace-page="prepare"></section><section data-workspace-page="trade"><div class="workspace-board-toolbar"><div class="workspace-board-layout">${Object.entries(layouts).map(([id,label])=>`<button type="button" data-board-layout="${id}" aria-pressed="false">${label}</button>`).join('')}<button type="button" data-board-choose>选择组合</button><button type="button" id="workspace-fullscreen">全屏 ⛶</button></div></div><div class="workspace-market-board"></div></section><section data-workspace-page="records"><div class="workspace-record-links"><h3>成交、费用与历史归属</h3><a class="button" data-nav href="/options/performance?${basketPerformanceQuery(item)}">全部交易记录 →</a><a class="button" data-nav href="/options/baskets/${encodeURIComponent(item.basket_id)}?intent=archive">组合归档详情 →</a></div></section>`;
  const preparation = shell.querySelector<HTMLElement>('[data-workspace-page=prepare]')!;
  const policy = object(spec.entry_policy), exit = object(spec.exit_policy);
  const fact = (label: string, value: unknown) => `<div><dt>${label}</dt><dd>${esc(display(value))}</dd></div>`;
  preparation.innerHTML = `<div class="preparation-heading"><div><h2>${running?'修改交易设置':plan.spec?'已保存，可以开始交易':'设置本次交易计划'}</h2><p>保存设置后点击开始交易；交易中也可以修改价格与执行设置。</p></div><div class="preparation-actions"><button type="button" data-open-plan class="primary">修改并保存交易设置</button><button type="button" data-open-ai>AI 与方案建议</button><button type="button" data-workspace-view="trade">图上调整价格</button></div></div><div class="preparation-cards"><section class="card pad"><h3>价格与退出摘要</h3><dl class="plan-facts">${fact('入场有符号净限价 / 每组',object(spec.order_policy).entry_signed_limit)}${fact('交易组数',spec.groups)}${fact('组合初始 SL',exit.initial_stop_value)}${fact('组合 TP',exit.take_profit_value)}${fact('退出算法',spec.plan_profile)}${fact('退出规则',object(exit.rule).mode)}</dl><p class="section-note">逐腿 A / B 参考、手填理由、模板与研究输入在计划弹窗中保留。</p></section><section class="card pad"><h3>执行与风险摘要</h3><dl class="plan-facts">${fact('启动方式',policy.mode==='DAILY_FIRST_APPROVED'?'每日首轮自动':'每日人工开始')}${fact('总轮次上限',policy.total_round_limit)}${fact('最大损失预算 / USD',object(spec.risk_policy).max_loss_cash)}${fact('购买力上限 / USD',object(spec.risk_policy).max_bp_claim)}${fact('必须退出时刻',exit.due_at)}${fact('隔夜政策',exit.overnight)}</dl></section></div>`;
  if (start) preparation.querySelector('.preparation-actions')!.append(start);
  if (schedule) {schedule.querySelector('#workspace-settings')?.remove(); preparation.append(schedule);}
  if (!unconfirmed) {originalSummary.remove(); originalSummary.classList.remove('workspace-pane'); preparation.append(originalSummary);}

  const facts = document.createElement('dialog'); facts.className = 'workspace-facts-dialog'; facts.id = 'workspace-facts-dialog';
  facts.innerHTML = '<header><h2>持仓、执行与保护详情</h2><button type="button" data-close-facts aria-label="关闭执行详情">×</button></header><div class="workspace-facts-body"></div><footer><button type="button" data-close-facts>返回交易台</button></footer>';
  const factsBody = facts.querySelector('.workspace-facts-body')!;
  if (overview) factsBody.append(overview);
  for (const id of ['workspace-entry','workspace-position','workspace-protection','workspace-legs']) {
    const pane = workspace.querySelector<HTMLElement>('#'+id);
    if (pane) {pane.hidden = id === 'workspace-legs';factsBody.append(pane);}
  }
  const execution = document.createElement('div');execution.dataset.workspaceExecution = '';factsBody.append(execution);
  for (const id of ['workspace-results','workspace-archive']) {
    const pane = workspace.querySelector<HTMLElement>('#'+id);
    if (pane) {pane.hidden = false;shell.querySelector('[data-workspace-page=records]')!.append(pane);}
  }
  market.remove(); shell.querySelector('.workspace-market-board')!.append(market);
  market.classList.add('workspace-board-primary');
  const marketTitle=market.querySelector('.workspace-panelhead h3');if(marketTitle)marketTitle.textContent=workspaceName(item);
  const stageBadge=document.createElement('span');stageBadge.className='badge workspace-title-status';stageBadge.dataset.stageName='';
  stageBadge.textContent=running?'交易中':plan.spec?'已保存':'未保存';
  const title=panel.ownerDocument.querySelector('#page-title')??marketTitle;
  title?.append(stageBadge);
  signal.addEventListener('abort',()=>stageBadge.remove(),{once:true});
  compactMarketPresentation(market,item.basket_id);
  for (const el of workspace.querySelectorAll(':scope > .workspace-stage-notice,:scope > .plan-statusbar,:scope > .workspace-toolbar,:scope > .workspace-grid')) el.remove();
  workspace.prepend(shell); workspace.append(facts);
  if (origin) shell.querySelector('[data-workspace-page=records]')!.append(origin);
  if (result) {result.setAttribute('aria-live','polite');workspace.append(result);}

  let view: View = running ? 'trade' : 'prepare', manualView = false, latest: Row | null = null;
  const showView = (next: View, manual = true) => {
    view = next; manualView ||= manual;
    const changed = workspace.dataset.workspaceView !== next;
    workspace.dataset.workspaceView = next;
    shell.querySelectorAll<HTMLElement>('[data-workspace-page]').forEach(el => el.hidden = el.dataset.workspacePage !== next);
    shell.querySelectorAll<HTMLButtonElement>('.workspace-view-tabs button').forEach(button => button.setAttribute('aria-current',button.dataset.workspaceView === next ? 'page' : 'false'));
    if (changed) workspace.dispatchEvent(new CustomEvent('workspace-view-change'));
  };
  const showTab = (tab: string) => {
    settings.querySelectorAll<HTMLElement>('[data-plan-tab-panel]').forEach(el => el.hidden = false);
    settings.querySelectorAll<HTMLButtonElement>('[data-plan-tab]').forEach(button=>button.setAttribute('aria-pressed',String(button.dataset.planTab===tab)));
    workspace.dispatchEvent(new CustomEvent('workspace-plan-tab',{detail:{tab}}));
  };
  const openPlan = (tab = 'prices') => {showTab(tab); if (!settings.open) settings.showModal();};
  settings.addEventListener('invalid', event => {
    const tab = (event.target as Element).closest<HTMLElement>('[data-plan-tab-panel]');
    if (tab) showTab(tab.dataset.planTabPanel!);
  }, {capture:true,signal});
  workspace.addEventListener('workspace-edit-plan',event=>{if(event.target===workspace)openPlan('prices');},{signal});
  workspace.addEventListener('click', event => {
    const button = (event.target as Element).closest<HTMLElement>('button'); if (!button) return;
    const owner=button.closest<HTMLElement>('.workspace-board-secondary')||workspace;
    if (button.dataset.workspaceView) showView(button.dataset.workspaceView as View);
    if (button.hasAttribute('data-open-plan')) openPlan();
    if (button.hasAttribute('data-open-ai')) {openPlan('intent');settings.querySelector<HTMLElement>('[data-recommend-plan]')?.focus();}
    if (button.dataset.planTab) showTab(button.dataset.planTab);
    if (button.hasAttribute('data-open-plan-review')) workspace.querySelector<HTMLButtonElement>('[data-check-prices]')?.click();
    if (button.hasAttribute('data-close-facts')) facts.close();
    if (button.hasAttribute('data-open-facts')) {facts.showModal();void loadExecution();}
    if (button.id === 'workspace-fullscreen') document.body.classList.toggle('options-workspace-fullscreen');
    if (button.dataset.paneCollapse) {
      const pane = owner.querySelector<HTMLElement>('#'+button.dataset.paneCollapse);pane?.classList.toggle('pane-collapsed');
      button.setAttribute('aria-expanded',String(!pane?.classList.contains('pane-collapsed')));
    }
    if (button.dataset.paneExpand) owner.querySelector('#'+button.dataset.paneExpand)?.classList.toggle('pane-expanded');
    if (button.dataset.chartExpand) owner.querySelector('#'+button.dataset.chartExpand)?.classList.toggle('pane-expanded');
  },{signal});
  workspace.addEventListener('workspace-execution-state',event=>{
    const update=(event as CustomEvent<Row>).detail;
    const active=update.status==='RUNNING'||['PREPARING','OPEN_REQUESTED','OPEN_ACCEPTED','OPEN_CANCEL_REQUESTED','ARMED','EXIT_REQUESTED','EXIT_WORKING','RECOVERING','RESIDUAL_EXPOSURE','FLAT_PENDING_RECONCILE'].includes(update.state);
    if(['CLOSED','CANCELED','BLOCKED'].includes(update.state)){
      stageBadge.textContent=update.state==='BLOCKED'?'启动受阻':update.state==='CANCELED'?'已取消':'本轮已结束';
      // Never re-enable the stale start_request captured by this workspace.
      if(!shell.querySelector('[data-refresh-trade-state]')){
        const refresh=document.createElement('button');refresh.type='button';refresh.dataset.refreshTradeState='';refresh.textContent='更新当前状态';
        refresh.addEventListener('click',()=>workspace.dispatchEvent(new CustomEvent('workspace-refresh-state',{bubbles:true})),{signal});
        shell.querySelector('.workspace-view-tabs')!.append(refresh);
      }
    }
    if(active){
      stageBadge.textContent='交易中';
      const start=workspace.querySelector<HTMLButtonElement>('#start-plan');if(start){start.disabled=true;start.hidden=true;}
      preparation.querySelector('h2')!.textContent='本次已开始，等待执行结果';
      if(!manualView)showView('trade',false);
    }
  },{signal});
  workspace.addEventListener('workspace-started',()=>{showView('trade');},{signal});
  workspace.addEventListener('workspace-stage',event=>{
    if (event.target !== workspace) return;
    const stage=(event as CustomEvent<Row>).detail.stage;
    stageBadge.textContent=stage==='archive'?'已结束':stage==='position'||running?'交易中':unconfirmed?'设置价格':'待交易';
    if (!manualView) showView(stage==='archive'?'records':stage==='position'||running?'trade':'prepare',false);
  },{signal});
  workspace.addEventListener('workspace-observation',event=>{
    if (event.target !== workspace) return;
    const detail=(event as CustomEvent<Row>).detail;
    if (detail.workspace) latest=detail.workspace;
  },{signal});
  let executionController:AbortController|undefined, executionLoading=false;
  async function loadExecution() {
    if (executionLoading) return;
    const roundId=latest?.round_id;
    if (!roundId) {execution.textContent='尚无当前轮次；开始交易后可在此管理委托、退出、隔夜与回执。';return;}
    executionLoading=true;executionController?.abort();executionController=new AbortController();
    const child=executionController;execution.textContent='正在读取本轮可用操作…';
    try {
      const round=await request<Row>('/rounds/'+encodeURIComponent(roundId),child.signal);
      if (child.signal.aborted || signal.aborted) return;
      execution.dataset.roundId=roundId;execution.innerHTML=roundActions()+'<p class="workspace-execution-error" role="alert"></p>';
      bindRoundActions(round,child.signal,esc,error=>{execution.querySelector('.workspace-execution-error')!.textContent=error instanceof Error?error.message:'操作未完成';},()=>{},execution);
    } catch(error) {if (!child.signal.aborted) execution.textContent=error instanceof Error?error.message:'本轮操作读取失败';}
    finally {executionLoading=false;}
  }
  facts.addEventListener('close',()=>{executionController?.abort();executionLoading=false;},{signal});
  document.addEventListener('keydown',event=>{if(event.key==='Escape'){workspace.querySelectorAll('.pane-expanded').forEach(el=>el.classList.remove('pane-expanded'));document.body.classList.remove('options-workspace-fullscreen');}},{signal});
  signal.addEventListener('abort',()=>{executionController?.abort();settings.close();facts.close();document.body.classList.remove('options-workspace-fullscreen');},{once:true});
  preparePlanComposer(settings,workspace,item,signal,esc);
  const reviewDialog=workspace.querySelector<HTMLDialogElement>('#price-review-dialog');
  if(reviewDialog){const inline=document.createElement('section');inline.id='price-review-inline';inline.hidden=true;inline.className='composer-inline-review';inline.setAttribute('aria-live','polite');while(reviewDialog.firstChild)inline.append(reviewDialog.firstChild);inline.querySelector('[data-close-review]')?.remove();settings.querySelector('.plan-compose-main')!.append(inline);reviewDialog.remove();}

  showTab('intent');showView(view,false);
  bindMarketBoard(workspace,item,signal,esc);
}

function bindMarketBoard(workspace:HTMLElement,item:Row,signal:AbortSignal,esc:Escape) {
  const board=workspace.querySelector<HTMLElement>('.workspace-market-board')!;
  const key='ati.options.board.v2:'+sessionSubject();
  let layout:Layout='single',selection:string[]=[],catalog:Row[]=[];
  try {const saved=JSON.parse(localStorage.getItem(key)||'null');if(saved && saved.layout in layouts){layout=saved.layout;selection=Array.isArray(saved.selection)?saved.selection.filter((v:unknown)=>typeof v==='string').slice(0,3).map((v:string)=>v===item.basket_id?'':v):[];}}catch{}
  const children=new Map<number,AbortController>();
  let epoch=0;
  const choose=document.createElement('dialog');choose.className='workspace-choose-dialog';choose.setAttribute('aria-labelledby','workspace-choose-title');workspace.append(choose);
  function save(){try{localStorage.setItem(key,JSON.stringify({layout,selection}));}catch{}}
  function renderChoose(){
    choose.innerHTML=`<header><h2 id="workspace-choose-title">选择交易台组合</h2><button type="button" data-close-board aria-label="关闭组合选择">×</button></header><div class="form-grid"><label>主窗口<input readonly value="${esc(workspaceName(item))}"></label>${Array.from({length:Math.max(1,count(layout)-1)},(_,i)=>`<label>窗口 ${i+2}<select data-board-slot="${i}"><option value="">请选择组合</option>${catalog.filter(c=>c.basket_id!==item.basket_id).map(c=>`<option value="${esc(c.basket_id)}" ${selection[i]===c.basket_id?'selected':''}>${esc(workspaceName(c))} · ${esc(c.status)}</option>`).join('')}</select></label>`).join('')}</div><p class="section-note">每个窗口独立查看行情和改价；主窗口通过侧栏切换。关闭窗口释放其订阅。</p><footer><button type="button" data-close-board>完成</button></footer>`;
  }
  async function renderBoard(){
    const current=++epoch;children.forEach(c=>c.abort());children.clear();
    board.querySelectorAll('.workspace-board-secondary').forEach(el=>el.remove());
    board.dataset.layout=layout;
    setBoardChartMode(board.querySelector<HTMLElement>('.workspace-board-primary')!,layout!=='single');
    workspace.querySelectorAll<HTMLButtonElement>('[data-board-layout]').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.boardLayout===layout)));
    workspace.querySelector<HTMLButtonElement>('[data-board-choose]')!.disabled=layout==='single';
    // A hidden trading desk owns no quote streams, including comparisons.
    if (workspace.dataset.workspaceView !== 'trade') return;
    for(let i=0;i<count(layout)-1;i++) {
      const host=document.createElement('section');host.className='workspace-board-secondary card workspace-pane';board.append(host);
      const id=selection[i];
      if (!id){host.innerHTML='<div class="empty"><h3>添加一个交易组合</h3><button type="button" data-board-choose>选择组合</button></div>';continue;}
      host.innerHTML='<p class="pad">正在读取组合行情…</p>';
      const child=new AbortController();children.set(i,child);
      void (async()=>{
        try {
          const detail=await request<Row>('/baskets/'+encodeURIComponent(id),child.signal);
          if (signal.aborted||child.signal.aborted||current!==epoch)return;
          const activeItem=detail.status==='RUNNING'&&detail.plan?.spec?{...detail,draft:null}:detail;
          host.innerHTML=`<header class="workspace-board-caption"><h3>${esc(workspaceName(detail))}</h3><a class="button" data-nav href="/options/baskets/${encodeURIComponent(id)}">进入组合 →</a></header><div class="board-live-quote"><strong data-underlying-summary>等待底层行情</strong><small data-underlying-summary-time></small></div><section id="workspace-market"><div class="workspace-pane-body pad">${marketMarkup(activeItem,esc)}</div></section><p class="pad" data-board-position>正在读取持仓…</p>`;
          host.dataset.basketId=id;compactMarketPresentation(host,id);setBoardChartMode(host,true);
          host.addEventListener('workspace-observation',event=>{
            event.stopPropagation();const detail=(event as CustomEvent<Row>).detail,facts=detail.workspace;
            const output=host.querySelector<HTMLElement>('[data-board-position]')!;
            if(facts){const p=facts.position;output.textContent=`持仓 ${p?.matched_groups??'待核对'} 组 · 浮动 PnL ${p?.unrealized_gross_cash??'待行情'} USD · SL ${facts.protection?.effective_stop_value??'待核对'} · ${facts.next_action_reason??''}`;}
            workspace.closest('#detail')?.dispatchEvent(new CustomEvent('workspace-observation',{detail:{...detail,basket_id:id}}));
          },{signal:child.signal});
          host.addEventListener('workspace-edit-plan',event=>{
            event.stopPropagation();const edit=object((event as CustomEvent<Row>).detail);
            if(edit.scope==='plan'&&edit.value!==undefined){try{sessionStorage.setItem(priceIntentKey(id),JSON.stringify({edit,resourceVersion:detail.resource_version,planVersion:workspaceSpec(detail).plan_version,at:Date.now()}));}catch{}}
            location.href='/options/baskets/'+encodeURIComponent(id)+'?intent=plan';
          },{signal:child.signal});
          bindMarket(host,activeItem,child.signal,esc);
        } catch(error){if(!child.signal.aborted)host.innerHTML=`<div class="empty">${esc(error instanceof Error?error.message:'组合读取失败')}<button type="button" data-board-retry>重新读取</button></div>`;}
      })();
    }
  }
  workspace.addEventListener('click',event=>{
    const b=(event.target as Element).closest<HTMLElement>('button');if(!b)return;
    if(b.dataset.boardLayout){layout=b.dataset.boardLayout as Layout;save();void renderBoard();}
    if(b.hasAttribute('data-board-retry'))void renderBoard();
    if(b.hasAttribute('data-close-board'))choose.close();
    if(b.hasAttribute('data-board-choose')){
      renderChoose();if(!choose.open)choose.showModal();
      void request<Row>('/baskets?limit=100',signal).then(page=>{if(signal.aborted)return;catalog=Array.isArray(page.items)?page.items:[];renderChoose();}).catch(()=>{if(!signal.aborted)choose.insertAdjacentHTML('beforeend','<p role="alert">组合目录读取失败，请关闭后重试。</p>');});
    }
  },{signal});
  choose.addEventListener('change',event=>{const select=(event.target as Element).closest<HTMLSelectElement>('[data-board-slot]');if(select){selection[Number(select.dataset.boardSlot)]=select.value;save();void renderBoard();}},{signal});
  workspace.addEventListener('workspace-view-change',()=>{void renderBoard();},{signal});
  signal.addEventListener('abort',()=>{++epoch;children.forEach(c=>c.abort());choose.close();},{once:true});
  void renderBoard();
}



