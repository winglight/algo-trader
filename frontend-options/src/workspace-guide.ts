type Topic={title:string,before:string,during:string,after:string,boundary:string,terms:string[],selector:string,locate:string};
const glossary:Record<string,string>={
 '确认与开始':'确认冻结具体合约、版本和规则；开始、许可与订单是后续独立动作。查看指南不会执行其中任何一步。',
 '研究与执行报价':'模型估值及历史成交用于研究；实际入场还须当前可执行报价、权限、资金及真实会话证据。缺失不等于零。',
 '组合与轮次':'组合保留合约和计划版本；每轮订单、成交、费用与归属分别留存。新研究不能改写旧轮次。',
 '费用与样本':'暂计或缺失费用不能建立最终盈利、胜率或PF；缺失已关闭轮次投影时，完整合计保持未知。',
 '版本与来源':'确认计划固定版本及内容摘要。当前草案、当前行情和远端发布不会替换历史确认快照。',
 '权限与配置':'服务已配置、页面可读或管理员身份，不代表券商权限、资金准入或订单许可已经有效。',
 '回传与ACK':'只有匹配批次、版本及内容摘要的ACK表示已接收；发送中或本地导出均不等于云端确认。',
 '时钟与边界':'纽约ET与UTC明确区分。设备时钟只作显示；真实会话、报价有效期和执行边界由后端证据判定。',
 '订单与成交':'请求受理不是成交。成交、费用、剩余归属与对账事实分别核对；未知状态不能当作仓位为零。'
};
const topics:Record<string,Topic>={
 inbox:{title:'接收与逐腿复核',before:'核对包来源、合约身份、观点期限和当前执行账户。研究组合不包含开始许可。',during:'比较云端冻结参考与本地复核时点；历史K线仅供研究，回执逐项状态以留存内容为准。',after:'只有明确接受才创建本地草案，后续估价、预检和确认分别进行。',boundary:'指南不重新复核、不接受组合、不修改账户连接；无当前精确映射时不替换近似合约。',terms:['研究与执行报价','确认与开始'],selector:'.import-review-item',locate:'定位逐腿复核'},
 library:{title:'独立组合与归档目录',before:'区分当前组合与已归档组合。卡片读取本地留存设置与已实现结果，当前浮盈可能未知。',during:'已归档目录只读原始确认快照；失效草案与已归档状态不同，不能把历史记录当作新许可。',after:'按明确组合进入估价或归档；重选必须形成新身份并重新导入。',boundary:'进入归档快照不重估、不订阅行情、不修改原订单或费用。',terms:['组合与轮次','版本与来源'],selector:'[data-library-view="archived"]',locate:'定位已归档目录'},
 archive:{title:'归档与原始确认快照',before:'核对原确认版本、内容摘要及参考来源；原执行代次可能不同于当前账户。',during:'只读原确认参数与实际轮次绩效，区分最终费用、暂计费用与缺失投影。',after:'返回已归档目录或实际绩效页面。新行情不改写历史结果。',boundary:'无确认快照就明确未知；指南不会创建新计划、修改原始成交或重启历史轮次。',terms:['版本与来源','费用与样本'],selector:'#archive-preview-open, a[href*="intent=archive"]',locate:'定位原始快照入口'},
 closed:{title:'已关闭轮次与归属复核',before:'轮次已关闭不代表整个组合已归档；同一组合可能还有其他历史轮次或新的草案。',during:'核对本轮实际成交、费用及归属结果，保留暂计和缺失信息。',after:'按明确入口查看本轮原始计划或对应实际绩效，不据此推断当前组合可再次入场。',boundary:'指南不会归档组合、修改成交费用或开始下一轮；当前状态只来自本轮留存事实。',terms:['组合与轮次','费用与样本','订单与成交'],selector:'a[href*="intent=archive"], .execution-panel, #round-live-summary',locate:'定位本轮留存事实与计划'},
 draft:{title:'估价草案与价格来源',before:'核对固定合约、组数、纽约时刻及报价来源；未提供用户观点时不生成预测路径。',during:'比较A报价、B模型和手填值，保存、预检、确认是独立步骤。',after:'检查服务端预检原因与版本，再决定后续操作。',boundary:'研究估值不是可执行盘口；指南不会保存、生成、采用、确认或开始任何计划。',terms:['研究与执行报价','确认与开始','时钟与边界'],selector:'#workspace-plan',locate:'定位逐合约价格计划'},
 confirmed:{title:'已确认计划与未核验入场条件',before:'核对已确认版本和有效期；确认记录本身不是成交证明。',during:'查看当前证据与阻断原因，不为改变状态而放宽计划。',after:'必要修订必须形成新的保存与预检证据，不能沿用旧许可。',boundary:'这里仅解释留存状态；不推断当前可执行、不授权或提交订单。',terms:['确认与开始','订单与成交'],selector:'#workspace-plan',locate:'定位留存计划'},
 running:{title:'运行标记与实际轮次核对',before:'组合标记运行中不等于已经持仓；须核对对应轮次的订单、成交和归属。',during:'留意等待、部分成交、对账及保护观察时点，不能用请求成功替代实际结果。',after:'由实际事实推动后续状态；停止新开仓与已有持仓保护分别管理。',boundary:'指南不会重试订单、撤改或退出；缺失持仓信息不能解释为已平仓。',terms:['订单与成交','组合与轮次'],selector:'#workspace-entry',locate:'定位入场观察'},
 position:{title:'实际成交与有效保护',before:'核对已保留实际数量、成交、费用和观察时点，不以草案数量替代。',during:'区分当前清算参考、模型值和有效保护；未知或过期证据保持未知。',after:'平仓结果仍需实际成交及归属对账，费用可能晚到。',boundary:'固定跟随保护只收紧；指南不改变阈值、不请求退出，不承诺止损价成交。',terms:['订单与成交','费用与样本'],selector:'#workspace-position, #round-live-positions, #round-live-summary',locate:'定位实际持仓观察'},
 records:{title:'轮次与委托记录',before:'先按环境、组合和状态筛选留存记录；列表本身不代表正在处理、阻断或已成交。',during:'核对每个对象的状态与观察时点；请求、委托、成交和归属分别保留。',after:'按明确记录打开只读详情，再核对具体事实。',boundary:'指南不读取券商、不刷新投影、不提交、撤改或重试订单。',terms:['订单与成交','组合与轮次'],selector:'#filters',locate:'定位轮次与委托筛选'},
 pending:{title:'请求处理中与事实等待',before:'查看实际留存状态、订单身份及已观察数量，不重复提交相同请求。',during:'请求、委托、逐腿成交、撤单回执和对账分别保留，部分成交不能当完整组合。',after:'只有真实回报和归属证据能建立持仓或归零结论。',boundary:'指南只解释状态，不触发刷新投影、查询券商、撤改或任何交易重试。',terms:['订单与成交','权限与配置'],selector:'#round-live-summary, .execution-panel, .summary-grid',locate:'定位轮次留存事实'},
 blocked:{title:'阻断与未知状态',before:'先区分缺失、陈旧、权限、版本变化及待对账原因。',during:'查看错误码及来源时点，按显式只读入口恢复查看；不能把未知解释成通过。',after:'修订、账户配置或交易动作需要各自独立流程和证据。',boundary:'指南不迁移Risk代次、不激活连接、不放宽风险或报价条件。',terms:['权限与配置','订单与成交'],selector:'#round-live-summary, #notice, [role="alert"]',locate:'定位当前阻断原因'},
 performance:{title:'实际绩效与统计覆盖',before:'核对PAPER/LIVE、纽约平仓日和模板版本，研究概率不是实际胜率。',during:'暂计费用、缺失投影及数据源异常分别显示；排序覆盖完整筛选结果。',after:'按需下钻实际轮次或导出当前明细；匹配CSV读取时点与覆盖状态。',boundary:'没有最终费用样本或完整投影时保持未知；指南不补样本或刷新投影。',terms:['费用与样本','组合与轮次'],selector:'.performance-summary',locate:'定位绩效口径与合计'},
 templates:{title:'本地版本与安装边界',before:'区分已安装规则、包版本、进程已加载状态与算法声明；未知声明不猜测。',during:'查看模板介绍、必需输入、限制及精确内容摘要。',after:'任何新定义仍需独立安装和本地验证，已确认计划固定原版本。',boundary:'查看指南不安装包、不应用模板、不把远端发布当本地已加载。',terms:['版本与来源','权限与配置'],selector:'[data-template-help]',locate:'定位模板介绍入口'},
 accounts:{title:'账户能力与风险限额',before:'核对当前账户环境、连接代次和证据来源。',during:'配置、权限、可用能力与Risk准入版本分别核对；限额读失败保持未知。',after:'通过明确只读入口重新读取；配置变更属于独立管理流程。',boundary:'指南不会连接激活、迁移代次、修改资金或账户限额。',terms:['权限与配置','研究与执行报价'],selector:'#account-limits-open',locate:'定位账户限额入口'},
 settings:{title:'最小化回传与接收确认',before:'确认当前配对、回传范围与同意版本，默认关闭不能被读取行为改变。',during:'先看字段说明，再核对批次及匹配ACK；不把导出或发送中当已接收。',after:'保持用户明确选择；本地原始事实与云端研究投影分别管理。',boundary:'指南不更改同意、不创建批次、不上传金融记录或凭据。',terms:['回传与ACK','版本与来源'],selector:'#research-fields-open',locate:'定位最小化字段说明'},
 calendar:{title:'纽约动作时钟与券商边界',before:'区分到期日期、计划时刻和券商确切会话边界。',during:'核对UTC及纽约ET；缺失最后交易或结算时刻不能猜测。',after:'需要时经明确入口读取边界，但读取不改已确认计划。',boundary:'指南不重取券商日历，不自动开始、确认或更改时刻。',terms:['时钟与边界','确认与开始'],selector:'#filters',locate:'定位日历筛选'},
 health:{title:'运行观察与保留事实',before:'循环状态和依赖配置不等于真实券商可用或交易资格。',during:'核对观察时点、持久队列和保留原因，必要时查看诊断或审计。',after:'依证据识别问题，再由各自管理入口处理。',boundary:'指南不重启服务、不重试控制、不下载诊断或刷新投影。',terms:['权限与配置','订单与成交'],selector:'.diagnostic-download',locate:'定位只读诊断入口'},
 audit:{title:'持久操作事件与因果链',before:'核对对象、版本、事件类型与UTC时点。',during:'请求受理、执行指令和实际成交分别记录，不能把单个事件当完整验收。',after:'按明确对象打开对应留存详情，历史事件不随当前行情重写。',boundary:'指南不重新执行历史命令，不更改原始记录。',terms:['订单与成交','版本与来源'],selector:'#filters',locate:'定位审计筛选'},
 notifications:{title:'通知与后续只读核对',before:'通知是当前用户留存事件，不自动赋予执行许可。',during:'按对象核对事件和后续事实，已读状态与交易状态不同。',after:'通过明确链接查看详情；必要时再由用户决定是否标记已读。',boundary:'指南不标记已读、不确认计划或开始交易。',terms:['订单与成交','确认与开始'],selector:'.notification-toolbar',locate:'定位通知筛选'}
};
export function workspaceGuide(){return '<dialog id="workspace-guide" class="proposal-dialog" aria-labelledby="workspace-guide-title"><header><h2 id="workspace-guide-title">操作指南</h2><button type="button" data-close-guide aria-label="关闭操作指南">×</button></header><div data-guide-body></div><p data-guide-status role="status"></p><footer><button type="button" data-guide-locate>显示关键位置</button><button type="button" data-close-guide>返回当前页面</button></footer></dialog>';}
export function guideContext(root:HTMLElement){
 const section=location.pathname.split('/')[2]||'inbox',detail=root.querySelector<HTMLElement>('#detail:not([hidden])'),state=detail?.dataset.guideState;
 if(section==='baskets'&&detail){
  if(new URLSearchParams(location.search).get('intent')==='archive'||state==='ARCHIVED')return {key:'archive',state};
  if(root.querySelector('.holding-workspace'))return {key:'position',state};
  if(['BLOCKED','RECONCILING','ERROR'].includes(state||''))return {key:'blocked',state};
  if(state==='RUNNING')return {key:'running',state};
  if(state==='DRAFT')return {key:'draft',state};
  return {key:detail.dataset.guideConfirmed==='true'?'confirmed':'blocked',state};
 }
 if(['rounds','orders'].includes(section)&&detail){
  if(state==='CLOSED')return {key:'closed',state};
  if(state==='OPEN')return {key:'position',state};
  return {key:['BLOCKED','RECONCILING','CANCELED','FAILED'].includes(state||'')?'blocked':'pending',state};
 }
 return {key:['orders','rounds'].includes(section)?'records':section==='baskets'?'library':Object.prototype.hasOwnProperty.call(topics,section)?section:'blocked',state};
}
export function bindWorkspaceGuide(root:HTMLElement,signal:AbortSignal,esc:(value:unknown)=>string,opener:HTMLElement){
 const dialog=root.querySelector<HTMLDialogElement>('#workspace-guide');if(!dialog)return;
 const body=dialog.querySelector<HTMLElement>('[data-guide-body]')!,status=dialog.querySelector<HTMLElement>('[data-guide-status]')!,locate=dialog.querySelector<HTMLButtonElement>('[data-guide-locate]')!;
 let focusReturn=opener;
 let selected=topics.library,highlight:HTMLElement|undefined,timer:number|undefined,priorTabindex:string|null=null;
 const clear=()=>{if(timer!==undefined)window.clearTimeout(timer);if(highlight){highlight.classList.remove('guide-located');if(priorTabindex===null)highlight.removeAttribute('tabindex');else highlight.setAttribute('tabindex',priorTabindex);}highlight=undefined;};
 const openGuide=(source:HTMLElement)=>{
  focusReturn=source;
  const context=guideContext(root);selected=topics[context.key];
  dialog.querySelector('#workspace-guide-title')!.textContent=selected.title;
  body.innerHTML=`<p class="section-note">当前页面 / 留存状态：${esc(context.state??'页面级说明；未读取具体交易状态')}</p>${[['操作前 · 先确认',selected.before],['操作中 · 观察变化',selected.during],['操作后 · 接下来',selected.after],['不能跳过的边界',selected.boundary]].map(([label,text])=>`<section><h3>${label}</h3><p>${text}</p></section>`).join('')}<section><h3>需要时再展开</h3>${selected.terms.map(term=>`<details class="guide-glossary"><summary>${term}</summary><p>${glossary[term]}</p></details>`).join('')}</section>`;
  status.textContent='';locate.textContent=selected.locate;dialog.showModal();
 };
 opener.addEventListener('click',()=>openGuide(opener),{signal});
 root.addEventListener('click',event=>{const source=(event.target as Element).closest<HTMLElement>('[data-open-guide]');if(source&&root.contains(source))openGuide(source);},{signal});
 dialog.querySelectorAll('[data-close-guide]').forEach(close=>close.addEventListener('click',()=>{dialog.close();focusReturn.focus();},{signal}));
 locate.addEventListener('click',()=>{
  const target=Array.from(root.querySelectorAll<HTMLElement>(selected.selector)).find(node=>!node.closest('[hidden],.pane-collapsed')&&getComputedStyle(node).display!=='none'&&getComputedStyle(node).visibility!=='hidden'&&(!node.closest('details:not([open])')||node.closest('details:not([open])')===node));
  if(!target){status.textContent='当前关键位置尚未显示；不自动展开、读取数据或触发操作。';return;}
  clear();highlight=target;priorTabindex=target.getAttribute('tabindex');target.setAttribute('tabindex','-1');target.classList.add('guide-located');dialog.close();
  target.scrollIntoView({behavior:'smooth',block:'center'});target.focus({preventScroll:true});timer=window.setTimeout(clear,4000);
 },{signal});
 signal.addEventListener('abort',()=>{clear();dialog.close();},{once:true});
}
