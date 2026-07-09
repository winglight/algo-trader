import React, { createContext, useCallback, useContext, useEffect, useMemo, useState } from 'react';

export type Language = 'zh' | 'en';
type TranslationEntry = { en: string; zh: string };

const STORAGE_KEY = 'ati.studio.language';
const ORIGINAL_TEXT = new WeakMap<Text, string>();
const ATTRIBUTES = ['placeholder', 'title', 'aria-label', 'alt'] as const;

const entries: TranslationEntry[] = [
  { en: 'Workflows', zh: '工作台' },
  { en: 'Research', zh: '研究' },
  { en: 'Agents', zh: 'Agents' },
  { en: 'Backtests', zh: '回测' },
  { en: 'Simulations', zh: '仿真' },
  { en: 'Open workflows', zh: '打开工作台' },
  { en: 'Studio navigation', zh: 'Studio 导航' },
  { en: 'User', zh: '用户' },
  { en: 'Version', zh: '版本' },
  { en: 'Updated', zh: '更新时间' },
  { en: 'Subscription', zh: '订阅' },
  { en: 'Valid until', zh: '有效期至' },
  { en: 'Credits', zh: 'Credits' },
  { en: 'Last credit change', zh: '最近 credits 变更' },
  { en: 'Feedback', zh: '反馈' },
  { en: 'Logout', zh: '退出登录' },
  { en: 'Loading studio workflows...', zh: '正在加载 Studio 工作台...' },
  { en: 'First-time guide', zh: '首次使用指引' },
  { en: 'Close guide', zh: '关闭指引' },
  { en: 'Credit-consuming actions', zh: '消耗 credits 的操作' },
  { en: 'Estimated cost markers', zh: '预估消耗标记' },
  { en: 'Current estimates', zh: '当前预估' },
  { en: 'No estimates are configured yet.', zh: '暂未配置预估。' },
  { en: 'Simulations', zh: '仿真' },
  { en: 'Strategy-level simulation runs backed by MariaDB.', zh: '由 MariaDB 支撑的策略级仿真运行。' },
  { en: 'New', zh: '新建' },
  { en: 'Refresh', zh: '刷新' },
  { en: 'Delete', zh: '删除' },
  { en: 'Select all visible', zh: '选择当前可见项' },
  { en: 'Loading simulations...', zh: '正在加载仿真...' },
  { en: 'No simulations found.', zh: '未找到仿真运行。' },
  { en: 'Select a simulation run.', zh: '请选择一个仿真运行。' },
  { en: 'Collapse simulation details', zh: '收起仿真详情' },
  { en: 'Expand simulation details', zh: '展开仿真详情' },
  { en: 'Simulation Again', zh: '再次仿真' },
  { en: 'Cancel', zh: '取消' },
  { en: 'Progress', zh: '进度' },
  { en: 'Last Heartbeat', zh: '最近心跳' },
  { en: 'Verdict', zh: '结论' },
  { en: 'Confidence', zh: '置信度' },
  { en: 'Window', zh: '窗口' },
  { en: 'Stages', zh: '阶段' },
  { en: 'Phase', zh: 'Phase' },
  { en: 'Stage', zh: '阶段' },
  { en: 'Status', zh: '状态' },
  { en: 'Scope', zh: '范围' },
  { en: 'Note', zh: '备注' },
  { en: 'Report', zh: '报告' },
  { en: 'Workflow', zh: 'Workflow' },
  { en: 'Verdict confidence', zh: '结论置信度' },
  { en: 'Signals/day', zh: 'Signals/日' },
  { en: 'Orders/day', zh: 'Orders/日' },
  { en: 'Backtest orders/day', zh: '回测 Orders/日' },
  { en: 'Objective', zh: '目标' },
  { en: 'Confidence calculation', zh: '置信度计算' },
  { en: 'What this run checks', zh: '本次运行检查项' },
  { en: 'Conclusion', zh: '结论' },
  { en: 'Diagnostics', zh: '诊断' },
  { en: 'Trend flips', zh: '趋势翻转' },
  { en: 'Repeat rate', zh: '重复率' },
  { en: 'Risk coverage', zh: 'Risk 覆盖率' },
  { en: 'Exit events', zh: '退出事件' },
  { en: 'Fill prob', zh: '成交概率' },
  { en: 'Exp slip', zh: '预期滑点' },
  { en: 'Trade Performance', zh: '交易表现' },
  { en: 'Closed trades', zh: '已平仓交易' },
  { en: 'Total PnL', zh: '总 PnL' },
  { en: 'Win rate', zh: '胜率' },
  { en: 'Profit factor', zh: '盈利因子' },
  { en: 'Max drawdown', zh: '最大回撤' },
  { en: 'Trades/year', zh: '交易/年' },
  { en: 'Recommendations', zh: '建议' },
  { en: 'LLM Evaluation', zh: 'LLM 评估' },
  { en: 'Recommendation', zh: '建议' },
  { en: 'LLM Log', zh: 'LLM 日志' },
  { en: 'Strengths', zh: '优势' },
  { en: 'Weaknesses', zh: '弱点' },
  { en: 'Risk Warnings', zh: '风险警告' },
  { en: 'Next Actions', zh: '下一步' },
  { en: 'Suggested Comparable Sweep', zh: '建议的可比 Sweep' },
  { en: 'Custom parameter preview', zh: '自定义参数预览' },
  { en: 'No further suggested sweep candidates are available for this run.', zh: '本次运行没有更多建议 sweep 候选。' },
  { en: 'MC Stress', zh: 'MC 压力测试' },
  { en: 'Loading MC stress report...', zh: '正在加载 MC 压力测试报告...' },
  { en: 'Score', zh: '分数' },
  { en: 'Orders', zh: '订单' },
  { en: 'Worst fill', zh: '最差成交' },
  { en: 'Worst slip', zh: '最差滑点' },
  { en: 'Commission', zh: '手续费' },
  { en: 'Risk block', zh: 'Risk 阻断' },
  { en: 'Order reject', zh: '订单拒绝' },
  { en: 'Execution', zh: '执行' },
  { en: 'Parameter', zh: '参数' },
  { en: 'Workflow Draft Patch', zh: 'Workflow 草稿补丁' },
  { en: 'Create a workflow manually', zh: '手动创建 workflow' },
  { en: 'Create a workflow with AI', zh: '用 AI 创建 workflow' },
  { en: 'Research ideas', zh: '研究想法' },
  { en: 'Canvas nodes', zh: '画布节点' },
  { en: 'Risk and exit specs', zh: 'Risk 与 Exit specs' },
  { en: 'RUN menu modes', zh: 'RUN 菜单模式' },
  { en: 'Fullscreen designer', zh: '全屏设计器' },
  { en: 'Workflow Detail', zh: 'Workflow 详情' },
  { en: 'Symbol', zh: '标的' },
  { en: 'Timeframe', zh: '周期' },
  { en: 'Duration', zh: '时长' },
  { en: 'Mode', zh: '模式' },
  { en: 'Asset Family', zh: '资产类别' },
  { en: 'Timezone', zh: '时区' },
  { en: 'Position Scope', zh: '持仓范围' },
  { en: 'Universe', zh: 'Universe' },
  { en: 'Instrument', zh: '品种' },
  { en: 'Exchange', zh: '交易所' },
  { en: 'Currency', zh: '币种' },
  { en: 'Description', zh: '描述' },
  { en: 'Preview', zh: '预览' },
  { en: 'Simulation', zh: '仿真' },
  { en: 'Notes', zh: '备注' },
  { en: 'Package', zh: 'Package' },
  { en: 'Workflow name', zh: 'Workflow 名称' },
  { en: 'Workflow description', zh: 'Workflow 描述' },
  { en: 'Category', zh: '分类' },
  { en: 'Tags', zh: '标签' },
  { en: 'Primary symbol', zh: '主标的' },
  { en: 'Universe symbols', zh: 'Universe 标的' },
  { en: 'Instrument type', zh: '品种类型' },
  { en: 'Preview enabled', zh: '启用预览' },
  { en: 'Preview disabled', zh: '禁用预览' },
  { en: 'Simulation enabled', zh: '启用仿真' },
  { en: 'Simulation disabled', zh: '禁用仿真' },
  { en: 'Stage List', zh: '阶段列表' },
  { en: 'Execution Stages', zh: '执行阶段' },
  { en: 'Stage Detail', zh: '阶段详情' },
  { en: 'Job ID', zh: '任务 ID' },
  { en: 'Action', zh: '操作' },
  { en: 'Started', zh: '开始时间' },
  { en: 'Finished', zh: '结束时间' },
  { en: 'Validation', zh: '校验' },
  { en: 'No validation issues.', zh: '没有校验问题。' },
  { en: 'Run validation to inspect workflow diagnostics.', zh: '运行校验以查看 workflow 诊断。' },
  { en: 'Bindings', zh: '绑定' },
  { en: 'Resolved Inputs', zh: '解析后的输入' },
  { en: 'Resolve bindings to inspect the node input map.', zh: '解析绑定以查看节点输入映射。' },
  { en: 'Async Runs', zh: '异步运行' },
  { en: 'Workflow Runs', zh: 'Workflow 运行' },
  { en: 'Run a workflow to create the first run record.', zh: '运行 workflow 后会创建第一条运行记录。' },
  { en: 'Artifacts', zh: '产物' },
  { en: 'Node Outputs', zh: '节点输出' },
  { en: 'Select a run node to inspect artifacts.', zh: '选择运行节点以查看产物。' },
  { en: 'Debug', zh: '调试' },
  { en: 'Single Node Debug', zh: '单节点调试' },
  { en: 'Run node debug to inspect raw output.', zh: '运行节点调试以查看原始输出。' },
  { en: 'Node Registry', zh: '节点注册表' },
  { en: 'input', zh: '输入' },
  { en: 'source', zh: '数据源' },
  { en: 'content', zh: '内容' },
  { en: 'analysis', zh: '分析' },
  { en: 'selector', zh: '选择器' },
  { en: 'feature', zh: '特征' },
  { en: 'decision', zh: '决策' },
  { en: 'exit', zh: '退出' },
  { en: 'risk', zh: '风控' },
  { en: 'execution', zh: '执行' },
  { en: 'strategy', zh: '策略' },
  { en: 'output', zh: '输出' },
  { en: 'planning', zh: '计划' },
  { en: 'workflow', zh: 'Workflow' },
  { en: 'general', zh: '通用' },
  { en: 'uncategorized', zh: '未分类' },
  { en: 'Market Bars', zh: '市场 K 线' },
  { en: 'Market Quote', zh: '行情快照' },
  { en: 'Option Chain', zh: '期权链' },
  { en: 'Realtime Subscription', zh: '实时订阅' },
  { en: 'News Fetch', zh: '新闻抓取' },
  { en: 'News Sentiment', zh: '新闻情绪' },
  { en: 'Market Regime', zh: '市场状态' },
  { en: 'Symbol Ranker', zh: '标的排序器' },
  { en: 'Indicator Pack', zh: '指标包' },
  { en: 'Signal Rule Engine', zh: '信号规则引擎' },
  { en: 'Coded Signal', zh: '代码信号' },
  { en: 'EE Signal Engine', zh: 'Exit Engine 信号引擎' },
  { en: 'Exit Engine Rule', zh: 'Exit Engine 规则' },
  { en: 'Signal Guardrails', zh: '信号护栏' },
  { en: 'Trend Guardrails', zh: '趋势护栏' },
  { en: 'Runtime Risk Rule', zh: '运行时风控规则' },
  { en: 'Volatility Range Gate', zh: '波动区间门控' },
  { en: 'Trade Signal Batch', zh: '交易信号批次' },
  { en: 'Account Positions', zh: '账户持仓' },
  { en: 'TrendTracker Strategy', zh: 'TrendTracker 策略' },
  { en: 'Trade Plan', zh: '交易计划' },
  { en: 'Workflow Subflow', zh: 'Workflow 子流程' },
  { en: 'Read inline bars or fetch historical candles via market_data_service.', zh: '读取内联 bars 或通过 market_data_service 拉取历史 K 线。' },
  { en: 'Read inline bars or fetch historical candles via market_data_service / Parquet.', zh: '读取内联 bars 或通过 market_data_service / Parquet 拉取历史 K 线。' },
  { en: 'Read market quotes and output market_snapshot.', zh: '读取行情快照并输出 market_snapshot。' },
  { en: 'Read option chain snapshots and output market_snapshot.', zh: '读取期权链快照并输出 market_snapshot。' },
  { en: 'Output realtime snapshot results in research/paper mode.', zh: '输出 research/paper 模式下的实时快照结果。' },
  { en: 'Fetch news and output content_bundle.', zh: '读取新闻并输出 content_bundle。' },
  { en: 'Analyze news bundles and output analysis_result.', zh: '对新闻 bundle 做情绪分析，输出 analysis_result。' },
  { en: 'Determine market regime from bars and news context.', zh: '结合 bars 和新闻上下文判断市场状态。' },
  { en: 'Output selection_result from feature_set and analysis_result.', zh: '根据 feature_set 和 analysis_result 输出 selection_result。' },
  { en: 'Compute HMA / RSI / ATR / ADX technical features and output feature_set.', zh: '计算 HMA / RSI / ATR / ADX 等技术特征，输出 feature_set。' },
  { en: 'Output decision_result from feature_set and rule configuration.', zh: '根据 feature_set 和规则配置输出 decision_result。' },
  { en: 'Implement custom trading signal logic with editable Python code.', zh: '通过可编辑 Python 代码实现自定义交易信号逻辑。' },
  { en: 'Output enhanced decision_result from feature_set and analysis_result.', zh: '结合 feature_set 与 analysis_result 输出增强 decision_result。' },
  { en: 'Represent one Exit Engine rule with node config and evaluate exit actions through shared ee_engine semantics.', zh: '用节点配置表达单条 Exit Engine 规则，并通过共享 ee_engine 语义评估退出动作。' },
  { en: 'Filter decision_result using account and market snapshots.', zh: '根据账户与市场快照过滤 decision_result。' },
  { en: 'Evaluate decision_result as allow/degrade/block before entry using multi-timeframe trend, regime, location, and execution quality.', zh: '在开仓前基于多周期趋势、regime、位置和执行质量对 decision_result 做 allow/degrade/block 评估。' },
  { en: 'Represent one risk.v2 rule with node config and execute allow/degrade/block through shared runtime risk semantics.', zh: '用节点配置表达单条 risk.v2 规则，并通过共享 runtime risk 语义执行 allow/degrade/block。' },
  { en: 'Filter low-volatility compression periods before entry using ATR, recent range, candle body, and directional efficiency.', zh: '在开仓前过滤 ATR、近期振幅、K 线实体和方向效率不足的低波动压缩时段。' },
  { en: 'Normalize decision_result into trade_signal_batch.', zh: '将 decision_result 标准化为 trade_signal_batch。' },
  { en: 'Read account/position snapshots and output market_snapshot.', zh: '读取账户/仓位快照并输出 market_snapshot。' },
  { en: 'Run TrendTracker Pine Script strategy logic. `signals` keeps historical triggers, while `runtimeSignals`/`latestSignal` only represent currently actionable signals.', zh: '执行 TrendTracker Pine Script 对应的趋势跟踪策略逻辑。`signals` 保留历史触发，`runtimeSignals`/`latestSignal` 只表示当前运行可发出的信号。' },
  { en: 'Convert strategy run results into a normalized trade plan.', zh: '将策略运行结果整理为标准化交易计划。' },
  { en: 'Run an existing sub-workflow and map its output back into the current DAG.', zh: '执行一个已存在的子工作流，并将其输出映射回当前 DAG。' },
  { en: 'Workflows', zh: 'Workflows' },
  { en: 'All', zh: '全部' },
  { en: 'Show workflow list', zh: '显示 workflow 列表' },
  { en: 'Hide workflow list', zh: '隐藏 workflow 列表' },
  { en: 'Search workflows', zh: '搜索 workflows' },
  { en: 'Create workflow', zh: '创建 workflow' },
  { en: 'Create workflow with agent', zh: '用 agent 创建 workflow' },
  { en: 'Workflow list count', zh: 'Workflow 列表数量' },
  { en: 'Loading workflows...', zh: '正在加载 workflows...' },
  { en: 'No workflow available.', zh: '暂无 workflow。' },
  { en: 'Loading more...', zh: '正在加载更多...' },
  { en: 'All workflows loaded.', zh: '已加载全部 workflows。' },
  { en: 'Conversation History', zh: '对话历史' },
  { en: 'No agent sessions yet.', zh: '暂无 agent 会话。' },
  { en: 'Loading more conversations...', zh: '正在加载更多对话...' },
  { en: 'Agents Detail', zh: 'Agents 详情' },
  { en: 'Agent session', zh: 'Agent 会话' },
  { en: 'Messages', zh: '消息' },
  { en: 'Conversation', zh: '对话' },
  { en: 'Generated Results', zh: '生成结果' },
  { en: 'Title', zh: '标题' },
  { en: 'ID', zh: 'ID' },
  { en: 'LLM Logs', zh: 'LLM 日志' },
  { en: 'Requests And Responses', zh: '请求与响应' },
  { en: 'Model', zh: '模型' },
  { en: 'Request', zh: '请求' },
  { en: 'Response', zh: '响应' },
  { en: 'No LLM request logs found for this conversation.', zh: '该对话暂无 LLM 请求日志。' },
  { en: 'Select an agent session from the left history list.', zh: '请从左侧历史中选择 agent 会话。' },
  { en: 'Submit feedback', zh: '提交反馈' },
  { en: 'Open Studio', zh: '打开studio' },
  { en: 'Member page', zh: '会员中心' },
  { en: 'Topic', zh: '相关主题类别' },
  { en: 'Feedback', zh: '反馈内容' },
  { en: 'Describe the issue, steps, or suggestion.', zh: '请描述问题现象、操作路径或你的建议。' },
  { en: 'Each user can keep only one open feedback item.', zh: '同一用户当前只能保留一个未关闭的反馈。' },
  { en: 'Cancel', zh: '取消' },
  { en: 'Send', zh: '发送' },
  { en: 'Sending...', zh: '发送中...' },
  { en: 'Member Center', zh: '会员后台' },
  { en: 'Enter feedback first', zh: '请填写反馈内容' },
  { en: 'Feedback submitted to cloud platform', zh: '反馈已提交到云平台' },
  { en: 'Failed to submit feedback', zh: '提交反馈失败' },
  { en: 'System error', zh: '系统报错' },
  { en: 'Usage issue', zh: '使用问题' },
  { en: 'Membership issue', zh: '会员问题' },
  { en: 'Hide debug info', zh: '隐藏调试信息' },
  { en: 'Show debug info', zh: '显示调试信息' },
  { en: 'Copied', zh: '已复制' },
  { en: 'Copy error info', zh: '复制错误信息' },
  { en: 'Submitted', zh: '已提交' },
  { en: 'Submit failed', zh: '提交失败' },
  { en: 'Submit issue', zh: '一键提交 issue' },
  { en: 'Dismiss notification', zh: '关闭通知' },
  { en: 'Page', zh: '页面' },
  { en: 'Source', zh: '来源' },
  { en: 'Priority', zh: '优先级' },
  { en: 'Operation', zh: '操作' },
  { en: 'Error message', zh: '错误信息' },
  { en: 'Frontend error', zh: '前端错误' },
  { en: 'Backend error', zh: '后端错误' }
];

const translateByText = new Map<string, TranslationEntry>();
entries.forEach((entry) => {
  translateByText.set(entry.en, entry);
  translateByText.set(entry.zh, entry);
});

export function normalizeLanguage(value: unknown): Language | null {
  const text = String(value ?? '').trim().toLowerCase();
  if (text === 'zh' || text.startsWith('zh-') || text === 'cn' || text === 'zh_cn') return 'zh';
  if (text === 'en' || text.startsWith('en-')) return 'en';
  return null;
}

export function readBrowserLanguage(): Language {
  if (typeof navigator === 'undefined') return 'en';
  const candidates = [
    ...(Array.isArray(navigator.languages) ? navigator.languages : []),
    navigator.language
  ];
  return candidates.some((item) => normalizeLanguage(item) === 'zh') ? 'zh' : 'en';
}

function readInitialLanguage(): Language {
  if (typeof window === 'undefined') return 'en';
  const saved = window.localStorage.getItem(STORAGE_KEY);
  return saved === 'en' || saved === 'zh' ? saved : readBrowserLanguage();
}

export function translateText(value: string, language: Language): string {
  const trimmed = value.trim();
  const entry = translateByText.get(trimmed);
  if (!entry) return value;
  const start = value.indexOf(trimmed);
  return `${value.slice(0, start)}${entry[language]}${value.slice(start + trimmed.length)}`;
}

function isStoredTranslation(value: string, original: string): boolean {
  return value === original || value === translateText(original, 'en') || value === translateText(original, 'zh');
}

function translateElementAttributes(element: Element, language: Language) {
  ATTRIBUTES.forEach((attribute) => {
    const current = element.getAttribute(attribute);
    if (!current) return;
    const key = `i18nOriginal${attribute.replace(/-([a-z])/g, (_, char: string) => char.toUpperCase())}`;
    const htmlElement = element as HTMLElement & { dataset: Record<string, string | undefined> };
    const storedOriginal = htmlElement.dataset[key];
    const original = storedOriginal && isStoredTranslation(current, storedOriginal) ? storedOriginal : current;
    htmlElement.dataset[key] = original;
    const translated = translateText(original, language);
    if (current !== translated) element.setAttribute(attribute, translated);
  });
}

function translateNode(node: Node, language: Language) {
  if (node.nodeType === Node.TEXT_NODE) {
    const textNode = node as Text;
    const current = textNode.nodeValue ?? '';
    const storedOriginal = ORIGINAL_TEXT.get(textNode);
    const original = storedOriginal && isStoredTranslation(current, storedOriginal) ? storedOriginal : current;
    ORIGINAL_TEXT.set(textNode, original);
    if (original.trim()) {
      const translated = translateText(original, language);
      if (textNode.nodeValue !== translated) textNode.nodeValue = translated;
    }
    return;
  }
  if (node.nodeType !== Node.ELEMENT_NODE) return;
  const element = node as Element;
  if (['SCRIPT', 'STYLE', 'CODE', 'PRE'].includes(element.tagName) || element.hasAttribute('data-i18n-skip')) return;
  translateElementAttributes(element, language);
  element.childNodes.forEach((child) => translateNode(child, language));
}

function applyTranslations(language: Language) {
  if (typeof document === 'undefined') return;
  translateNode(document.body, language);
  document.documentElement.lang = language === 'zh' ? 'zh-CN' : 'en';
}

const I18nContext = createContext<{ language: Language; setLanguage: (language: Language) => void } | null>(null);

export function I18nProvider({ children }: { children: React.ReactNode }) {
  const [language, setLanguageState] = useState<Language>(readInitialLanguage);
  const setLanguage = useCallback((next: Language) => {
    setLanguageState(next);
    if (typeof window !== 'undefined') window.localStorage.setItem(STORAGE_KEY, next);
  }, []);
  const value = useMemo(() => ({
    language,
    setLanguage
  }), [language, setLanguage]);

  useEffect(() => {
    applyTranslations(language);
    const observer = new MutationObserver(() => applyTranslations(language));
    observer.observe(document.body, { childList: true, subtree: true, characterData: true, attributes: true, attributeFilter: [...ATTRIBUTES] });
    return () => observer.disconnect();
  }, [language]);

  return <I18nContext.Provider value={value}>{children}</I18nContext.Provider>;
}

export function useI18n() {
  const context = useContext(I18nContext);
  if (!context) throw new Error('useI18n must be used inside I18nProvider');
  return context;
}

export function LanguageToggle({ className }: { className?: string }) {
  const { language, setLanguage } = useI18n();
  const nextLanguage = language === 'zh' ? 'en' : 'zh';
  return (
    <button
      type="button"
      className={className}
      onClick={() => setLanguage(nextLanguage)}
      title={language === 'zh' ? 'Switch to English' : '切换为中文'}
      aria-label={language === 'zh' ? 'Switch to English' : '切换为中文'}
    >
      {language === 'zh' ? 'EN' : '中文'}
    </button>
  );
}
