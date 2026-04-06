import { Fragment, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import PageHeader from './PageHeader';
import layoutStyles from './PageLayout.module.css';
import styles from './NewsLlmTrade.module.css';
import {
  createNewsTradeStrategy,
  fetchNewsLlmConfig,
  fetchNewsLlmRuntimeSnapshot,
  fetchStrategies,
  fetchStrategyTemplates,
  saveNewsLlmConfig,
  testNewsLlmPrompt,
  type NewsLlmConfig,
  type NewsLlmSourceConfig,
  type NewsLlmTestResult,
  type NewsLlmPromptTemplate,
  type NewsLlmStrategyBinding,
  type StrategySummary,
  type StrategyTemplateSummary
} from '@services/newsLlmTrade';
import {
  fetchNewsJob,
  fetchNews,
  listRecentNewsJobs,
  subscribeToNewsEvents,
  startNewsRefreshJob,
  startNewsSentimentJob,
  type NewsArticle,
  type NewsJobStatus
} from '@services/newsService';

const EMPTY_CONFIG: NewsLlmConfig = {
  symbols: [],
  sources: [],
  scheduleStartTimeUtc: '13:00',
  scheduleEndTimeUtc: '23:00',
  llm: {
    url: '',
    token: '',
    model: '',
    timeoutSeconds: 30
  },
  prompts: [],
  activePromptId: null,
  marketData: null,
  positionData: null,
  strategyBindings: []
};

const createPromptTemplate = (): NewsLlmPromptTemplate => {
  const suffix = Math.random().toString(16).slice(2, 8);
  return {
    id: `prompt-${Date.now()}-${suffix}`,
    name: '新模板',
    template:
      '你是新闻交易分析引擎。请基于附件 news.csv、market_data.csv、positions.csv 输出交易信号 JSON：{"signals":[{"symbol":"","action":"buy|sell|hold","confidence":0~1,"qty":正数或null,"sl":价格或null,"tp":价格或null,"strategy":"理由"}]}。如果 action=buy 或 sell，必须返回 qty/sl/tp；如果 action=hold，则 qty/sl/tp 必须为 null。',
    updatedAt: new Date().toISOString()
  };
};

const SENTIMENT_TEMPLATE_CONTENT =
  '你是金融新闻情绪分析器。请按 symbol 批量打分并返回 JSON：{"items":[{"sentiment":-1~1,"tag":"推荐买入|推荐卖出|看涨|看跌|中性","reason":"简短依据"}]}。仅使用新闻附件 news.csv（字段：title,published_at,symbol,content）。';

const TRADE_TEMPLATE_CONTENT =
  '你是新闻交易分析引擎。请读取新闻附件 news.csv（title,published_at,symbol,content）、市场数据附件 market_data.csv（timestamp,open,high,low,close,volume，最近开市4小时5m）、持仓附件 positions.csv（symbol,local_symbol,position,avg_cost），生成 JSON：{"signals":[{"symbol":"","action":"buy|sell|hold","confidence":0~1,"qty":正数或null,"sl":价格或null,"tp":价格或null,"strategy":"理由"}]}。如果 action=buy 或 sell，必须返回 qty/sl/tp；如果 action=hold，则 qty/sl/tp 必须为 null。';

const IB_PROVIDER_ALL_VALUE = '__ALL__';
const NEW_YORK_TIMEZONE = 'America/New_York';
const DEFAULT_SYMBOL_ALIASES: Record<string, string[]> = {
  NQ: ['QQQ', 'NDQ', 'NASDAQ'],
  MNQ: ['NQ', 'QQQ', 'NDQ', 'NASDAQ'],
  ES: ['SPY', 'S&P 500'],
  MES: ['ES', 'SPY', 'S&P 500'],
  RTY: ['IWM', 'RUSSELL 2000'],
  M2K: ['RTY', 'IWM', 'RUSSELL 2000']
};
const CONFIG_REFRESH_JOB_STORAGE_KEY = 'news-llm-trade:config-active-refresh-job-id';
const CONFIG_SENTIMENT_JOB_STORAGE_KEY = 'news-llm-trade:config-active-sentiment-job-id';

const SOURCE_PLACEHOLDER_HELP = [
  {
    token: '{{symbol}}',
    description: '原始标的代码。示例：TSLA、NQ、MNQ。适合站内搜索 URL。'
  },
  {
    token: '{{query}}',
    description: '按标的扩展后的搜索词。示例：NQ 会展开为 NQ futures、Nasdaq futures 等。适合 Google News 这类搜索源。'
  }
] as const;

const formatJson = (value: Record<string, unknown> | null): string => {
  if (!value) {
    return '';
  }
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return '';
  }
};

const formatTimestamp = (value?: string | null): string => {
  if (!value) {
    return '—';
  }
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) {
    return value;
  }
  return `${parsed.toLocaleDateString()} ${parsed.toLocaleTimeString([], {
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit'
  })}`;
};

const formatDurationEstimate = (value: unknown): string | null => {
  const seconds = typeof value === 'number' ? Math.max(0, Math.round(value)) : Number.NaN;
  if (!Number.isFinite(seconds)) {
    return null;
  }
  if (seconds < 60) {
    return `约 ${seconds} 秒`;
  }
  const minutes = Math.floor(seconds / 60);
  const remainingSeconds = seconds % 60;
  return remainingSeconds > 0 ? `约 ${minutes} 分 ${remainingSeconds} 秒` : `约 ${minutes} 分钟`;
};

const formatRefreshProgress = (job: NewsJobStatus): string => {
  const result = job.result ?? {};
  const currentSymbol = typeof result.current_symbol === 'string' ? result.current_symbol : job.symbol ?? '';
  const currentSource = typeof result.current_source_name === 'string' ? result.current_source_name : '';
  const fetchedCount = typeof result.current_fetched_count === 'number' ? result.current_fetched_count : null;
  const totalFetched = typeof result.total_fetched === 'number' ? result.total_fetched : null;
  const totalIngested = typeof result.total_ingested === 'number' ? result.total_ingested : null;
  const etaLabel = formatDurationEstimate(result.eta_seconds);
  const segments = [`${Math.round(job.progress * 100)}%`];
  if (currentSymbol || currentSource) {
    segments.push([currentSymbol, currentSource].filter(Boolean).join(' / '));
  }
  if (fetchedCount !== null) {
    segments.push(`当前来源 ${fetchedCount} 条`);
  }
  if (totalFetched !== null || totalIngested !== null) {
    segments.push(`累计抓取 ${totalFetched ?? 0} / 入库 ${totalIngested ?? 0}`);
  }
  if (etaLabel) {
    segments.push(etaLabel);
  }
  if (job.message) {
    segments.push(job.message);
  }
  return segments.join(' · ');
};

const getRefreshMetrics = (job: NewsJobStatus | null) => {
  const result = job?.result ?? {};
  return {
    symbol: typeof result.current_symbol === 'string' ? result.current_symbol : job?.symbol ?? '—',
    source: typeof result.current_source_name === 'string' ? result.current_source_name : '—',
    currentFetched:
      typeof result.current_fetched_count === 'number' ? result.current_fetched_count : 0,
    totalFetched: typeof result.total_fetched === 'number' ? result.total_fetched : 0,
    totalIngested: typeof result.total_ingested === 'number' ? result.total_ingested : 0,
    completedSources:
      typeof result.completed_sources === 'number' ? result.completed_sources : 0,
    totalSources: typeof result.total_sources === 'number' ? result.total_sources : 0,
    eta: formatDurationEstimate(result.eta_seconds) ?? '—'
  };
};

const getFailedSourceDetails = (job: NewsJobStatus | null) => {
  const result = job?.result ?? {};
  const sourceResults = Array.isArray(result.source_results) ? result.source_results : [];
  return sourceResults
    .filter((entry): entry is Record<string, unknown> => Boolean(entry) && typeof entry === 'object')
    .filter((entry) => {
      const status = String(entry.status ?? '').toLowerCase();
      return status === 'error' || status === 'empty';
    })
    .map((entry) => {
      const status = String(entry.status ?? '').toLowerCase();
      const errorClass = String(entry.error_class ?? '').trim();
      const rawMessage = String(entry.error_message ?? entry.message ?? '').trim();
      const emptyReason = String(
        (entry.diagnostics as Record<string, unknown> | undefined)?.empty_reason ?? ''
      ).trim();
      const errorMessage = rawMessage || (emptyReason === 'no_recent_provider_results'
        ? '最近窗口内没有可用新闻'
        : emptyReason === 'providers_returned_only_stale_or_bodyless_news'
          ? '上游只返回了陈旧或无正文的新闻'
          : '未返回详细错误信息');
      let suggestion = '查看该源的抓取日志并重新测试来源配置。';
      if (status === 'empty' && emptyReason === 'no_recent_provider_results') {
        suggestion = '该来源当前没有最近新闻，可等待下一次有新稿件时再刷新，或检查 symbol/来源是否合理。';
      } else if (status === 'empty' && emptyReason === 'providers_returned_only_stale_or_bodyless_news') {
        suggestion = '该来源当前只有陈旧或无正文新闻。建议保留该源用于标题级监控，并结合其他来源补正文。';
      } else if (errorClass.toLowerCase() === 'blocked_by_antibot') {
        suggestion = '上游站点触发反爬。建议禁用该自定义源，或改用可稳定访问的新闻源。';
      } else if (errorClass.toLowerCase() === 'connecterror' || errorClass.toLowerCase() === 'marketdataclientunavailable') {
        suggestion = '检查 market_data 服务与 IB 网关连通性，再重新刷新。';
      } else if (errorClass.toLowerCase() === 'timeout' || errorClass.toLowerCase() === 'readtimeout') {
        suggestion = '上游响应超时。建议先单独测试该来源，确认 provider 或 URL 是否可用。';
      }
      return {
        sourceName: String(entry.source_name ?? entry.source_id ?? '未知来源'),
        errorClass: errorClass || (status === 'empty' ? 'empty' : 'unknown_error'),
        errorMessage: errorMessage || '未返回详细错误信息',
        suggestion
      };
    });
};

const normalizeDetail = (value: string): string =>
  value
    .replace(/\u00A0/g, ' ')
    .replace(/&nbsp;/gi, ' ')
    .replace(/\s+/g, ' ')
    .trim();

const formatUtcClock = (value: string, fallback: string): string => {
  const normalized = String(value || '').trim();
  const matched = normalized.match(/^(\d{1,2}):(\d{1,2})$/);
  if (!matched) {
    return fallback;
  }
  const hours = Number(matched[1]);
  const minutes = Number(matched[2]);
  if (!Number.isInteger(hours) || !Number.isInteger(minutes) || hours < 0 || hours > 23 || minutes < 0 || minutes > 59) {
    return fallback;
  }
  return `${String(hours).padStart(2, '0')}:${String(minutes).padStart(2, '0')}`;
};

const nyDateFormatter = new Intl.DateTimeFormat('en-CA', {
  timeZone: NEW_YORK_TIMEZONE,
  year: 'numeric',
  month: '2-digit',
  day: '2-digit'
});

const nyTimeFormatter = new Intl.DateTimeFormat('en-GB', {
  timeZone: NEW_YORK_TIMEZONE,
  hour12: false,
  hour: '2-digit',
  minute: '2-digit'
});

const utcToNyClock = (utcClock: string): string => {
  const normalized = formatUtcClock(utcClock, '13:00');
  const [hours, minutes] = normalized.split(':').map((value) => Number(value));
  const now = new Date();
  const probe = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate(), hours, minutes));
  return nyTimeFormatter.format(probe);
};

const nyToUtcClock = (nyClock: string, fallback: string): string => {
  const normalizedTarget = formatUtcClock(nyClock, fallback);
  const targetDateKey = nyDateFormatter.format(new Date());
  const now = new Date();
  for (let minuteOffset = 0; minuteOffset < 1440; minuteOffset += 1) {
    const candidate = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate(), 0, minuteOffset));
    if (nyDateFormatter.format(candidate) !== targetDateKey) {
      continue;
    }
    if (nyTimeFormatter.format(candidate) === normalizedTarget) {
      return `${String(candidate.getUTCHours()).padStart(2, '0')}:${String(candidate.getUTCMinutes()).padStart(2, '0')}`;
    }
  }
  return formatUtcClock(fallback, '13:00');
};

const isMeaningfulDetail = (detail: string, title: string): boolean => {
  const normalizedDetail = normalizeDetail(detail).toLowerCase();
  const normalizedTitle = normalizeDetail(title).toLowerCase();
  if (!normalizedDetail || normalizedDetail.length < 12) {
    return false;
  }
  const compactDetail = normalizedDetail.replace(/[\s\-—|,:;.!?"'`]+/g, '');
  const compactTitle = normalizedTitle.replace(/[\s\-—|,:;.!?"'`]+/g, '');
  if (!compactDetail || !compactTitle) {
    return false;
  }
  if (compactDetail === compactTitle) {
    return false;
  }
  if (compactDetail.startsWith(compactTitle) || compactDetail.includes(compactTitle)) {
    return compactDetail.length - compactTitle.length >= 40;
  }
  return true;
};

interface DisplaySignal {
  symbol: string;
  action: string;
  confidence: number | null;
  strategy: string | null;
  qty: number | null;
  sl: number | null;
  tp: number | null;
}

const createDefaultBinding = (symbol: string): NewsLlmStrategyBinding => ({
  symbol,
  strategyId: null,
  strategyName: null,
  templateId: 'news_llm_trade',
  defaultQuantity: 1,
  enabled: true,
  autoStart: true,
  lastBoundAt: null
});

const reconcileStrategyBindings = (
  symbols: NewsLlmConfig['symbols'],
  bindings: NewsLlmStrategyBinding[]
): NewsLlmStrategyBinding[] => {
  const bindingMap = new Map(
    bindings
      .filter((entry) => entry.symbol.trim().length > 0)
      .map((entry) => [entry.symbol.trim().toUpperCase(), { ...entry, symbol: entry.symbol.trim().toUpperCase() }])
  );
  return symbols
    .map((entry) => entry.symbol.trim().toUpperCase())
    .filter((symbol, index, items) => symbol.length > 0 && items.indexOf(symbol) === index)
    .map((symbol) => bindingMap.get(symbol) ?? createDefaultBinding(symbol));
};

const parseLooseJson = (value: unknown): unknown => {
  if (typeof value !== 'string') {
    return value;
  }
  const text = value.trim();
  if (!text) {
    return value;
  }
  try {
    const parsed = JSON.parse(text);
    if (typeof parsed === 'string' && parsed.trim() !== text) {
      return parseLooseJson(parsed);
    }
    return parsed;
  } catch {
    return value;
  }
};

const toNumber = (value: unknown): number | null => {
  if (typeof value === 'number' && Number.isFinite(value)) {
    return value;
  }
  if (typeof value === 'string') {
    const parsed = Number.parseFloat(value);
    if (Number.isFinite(parsed)) {
      return parsed;
    }
  }
  return null;
};

const normalizeSignalResponse = (payload: unknown, fallbackSymbol: string): DisplaySignal[] => {
  const normalizedPayload = parseLooseJson(payload);
  const signalContainer =
    normalizedPayload && typeof normalizedPayload === 'object' && !Array.isArray(normalizedPayload)
      ? ((normalizedPayload as Record<string, unknown>).signals ??
        (normalizedPayload as Record<string, unknown>).signal ??
        normalizedPayload)
      : normalizedPayload;
  const entries = Array.isArray(signalContainer) ? signalContainer : [signalContainer];
  return entries
    .filter((entry): entry is Record<string, unknown> => Boolean(entry) && typeof entry === 'object' && !Array.isArray(entry))
    .map((entry) => {
      const action = typeof entry.action === 'string' ? entry.action.trim().toLowerCase() : '';
      const symbol = typeof entry.symbol === 'string' && entry.symbol.trim() ? entry.symbol.trim().toUpperCase() : fallbackSymbol;
      if (!action || !symbol) {
        return null;
      }
      return {
        symbol,
        action,
        confidence: toNumber(entry.confidence ?? entry.score ?? entry.probability),
        strategy: typeof entry.strategy === 'string' ? entry.strategy : typeof entry.reason === 'string' ? entry.reason : null,
        qty: toNumber(entry.qty ?? entry.quantity ?? entry.size),
        sl: toNumber(entry.sl ?? entry.stop_loss ?? entry.stopLoss),
        tp: toNumber(entry.tp ?? entry.take_profit ?? entry.takeProfit)
      } satisfies DisplaySignal;
    })
    .filter((entry): entry is DisplaySignal => entry !== null);
};

const formatActionLabel = (action: string): string => {
  switch (action.toLowerCase()) {
    case 'buy':
      return '买入';
    case 'sell':
      return '卖出';
    case 'hold':
      return '观望';
    default:
      return action;
  }
};

function NewsLlmTradeConfigPage() {
  const [config, setConfig] = useState<NewsLlmConfig>(EMPTY_CONFIG);
  const [marketDataView, setMarketDataView] = useState('');
  const [positionDataView, setPositionDataView] = useState('');
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [success, setSuccess] = useState<string | null>(null);
  const [testSymbol, setTestSymbol] = useState('');
  const [testStatus, setTestStatus] = useState<string | null>(null);
  const [newsRefreshStatus, setNewsRefreshStatus] = useState<string | null>(null);
  const [newsAiStatus, setNewsAiStatus] = useState<string | null>(null);
  const [snapshotStatus, setSnapshotStatus] = useState<string | null>(null);
  const [previewPrompt, setPreviewPrompt] = useState<string>('');
  const [previewAttachments, setPreviewAttachments] = useState<Record<string, string>>({});
  const [testResponse, setTestResponse] = useState<unknown>(null);
  const [newsItems, setNewsItems] = useState<NewsArticle[]>([]);
  const [newsTotal, setNewsTotal] = useState(0);
  const [newsLoading, setNewsLoading] = useState(false);
  const [newsRefreshing, setNewsRefreshing] = useState(false);
  const [newsAiRunning, setNewsAiRunning] = useState(false);
  const [activeRefreshJobId, setActiveRefreshJobId] = useState<string | null>(null);
  const [activeSentimentJobId, setActiveSentimentJobId] = useState<string | null>(null);
  const [activeRefreshJob, setActiveRefreshJob] = useState<NewsJobStatus | null>(null);
  const [snapshotLoading, setSnapshotLoading] = useState(false);
  const [selectedNewsId, setSelectedNewsId] = useState<string | null>(null);
  const [newsSortBy, setNewsSortBy] = useState<'time' | 'sentiment'>('time');
  const [newsSortOrder, setNewsSortOrder] = useState<'asc' | 'desc'>('desc');
  const [strategyTemplates, setStrategyTemplates] = useState<StrategyTemplateSummary[]>([]);
  const [strategies, setStrategies] = useState<StrategySummary[]>([]);
  const [bindingStatus, setBindingStatus] = useState<string | null>(null);
  const [bindingLoadingSymbol, setBindingLoadingSymbol] = useState<string | null>(null);
  const activeRefreshJobIdRef = useRef<string | null>(null);
  const activeSentimentJobIdRef = useRef<string | null>(null);
  const refreshNewsRef = useRef<() => Promise<void>>(async () => {});
  const refreshAwaiterRef = useRef<{
    resolve: ((job: NewsJobStatus) => void) | null;
    reject: ((error: Error) => void) | null;
  }>({ resolve: null, reject: null });
  const lastSavedBindingSnapshotRef = useRef('[]');

  const activePrompt = useMemo(
    () => config.prompts.find((prompt) => prompt.id === config.activePromptId) ?? null,
    [config.prompts, config.activePromptId]
  );
  const newsTradeStrategies = useMemo(
    () =>
      strategies.filter(
        (entry) => (entry.templateId ?? entry.strategyType ?? '').trim().toLowerCase() === 'news_llm_trade'
      ),
    [strategies]
  );
  const sortedNewsItems = useMemo(() => {
    const items = [...newsItems];
    items.sort((left, right) => {
      if (newsSortBy === 'sentiment') {
        const delta = left.sentiment - right.sentiment;
        return newsSortOrder === 'asc' ? delta : -delta;
      }
      const leftTime = Date.parse(left.publishedAt);
      const rightTime = Date.parse(right.publishedAt);
      const safeLeft = Number.isNaN(leftTime) ? 0 : leftTime;
      const safeRight = Number.isNaN(rightTime) ? 0 : rightTime;
      return newsSortOrder === 'asc' ? safeLeft - safeRight : safeRight - safeLeft;
    });
    return items;
  }, [newsItems, newsSortBy, newsSortOrder]);

  const hasVisibleSource = useMemo(
    () => sortedNewsItems.some((item) => Boolean(item.source && item.source.trim())),
    [sortedNewsItems]
  );

  const toggleSort = useCallback((key: 'time' | 'sentiment') => {
    setNewsSortBy((currentKey) => {
      if (currentKey === key) {
        setNewsSortOrder((currentOrder) => (currentOrder === 'desc' ? 'asc' : 'desc'));
        return currentKey;
      }
      setNewsSortOrder(key === 'time' ? 'desc' : 'desc');
      return key;
    });
  }, []);
  const resolvedSymbol = useMemo(() => {
    const entered = testSymbol.trim().toUpperCase();
    if (entered) {
      return entered;
    }
    const firstEnabled = config.symbols.find((entry) => entry.enabled && entry.symbol.trim());
    return firstEnabled ? firstEnabled.symbol.trim().toUpperCase() : '';
  }, [testSymbol, config.symbols]);
  const previewSignals = useMemo(
    () => normalizeSignalResponse(testResponse, resolvedSymbol),
    [testResponse, resolvedSymbol]
  );
  const enabledSourceCount = useMemo(
    () => config.sources.filter((entry) => entry.enabled).length,
    [config.sources]
  );
  const perSourceNewsLimit = useMemo(
    () =>
      config.sources
        .filter((entry) => entry.enabled)
        .reduce((max, entry) => Math.max(max, Math.max(1, entry.limitPerSymbol || 20)), 20),
    [config.sources]
  );
  const newsFetchLimit = useMemo(
    () => Math.max(20, Math.min(200, enabledSourceCount * perSourceNewsLimit)),
    [enabledSourceCount, perSourceNewsLimit]
  );
  const promptNewsLimit = useMemo(() => Math.min(newsFetchLimit, 50), [newsFetchLimit]);

  const refreshConfig = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const response = await fetchNewsLlmConfig();
      const nextConfig = response.config ?? EMPTY_CONFIG;
      const reconciledConfig = {
        ...nextConfig,
        strategyBindings: reconcileStrategyBindings(nextConfig.symbols, nextConfig.strategyBindings ?? [])
      };
      setConfig(reconciledConfig);
      lastSavedBindingSnapshotRef.current = JSON.stringify(reconciledConfig.strategyBindings ?? []);
      setMarketDataView(formatJson(reconciledConfig.marketData ?? null));
      setPositionDataView(formatJson(reconciledConfig.positionData ?? null));
    } catch (err) {
      setError(err instanceof Error ? err.message : '读取配置失败');
    } finally {
      setLoading(false);
    }
  }, []);

  const refreshStrategyResources = useCallback(async () => {
    try {
      const [templateItems, strategyItems] = await Promise.all([
        fetchStrategyTemplates(),
        fetchStrategies()
      ]);
      setStrategyTemplates(templateItems);
      setStrategies(strategyItems);
    } catch (_error) {
      return;
    }
  }, []);

  const refreshNews = useCallback(async () => {
    setNewsLoading(true);
    try {
      const result = await fetchNews({
        symbol: resolvedSymbol || undefined,
        limit: newsFetchLimit
      });
      setNewsItems(result.items);
      setNewsTotal(result.total);
      setSelectedNewsId((prev) => {
        if (!prev) {
          return result.items[0]?.id ?? null;
        }
        return result.items.some((entry) => entry.id === prev) ? prev : result.items[0]?.id ?? null;
      });
    } catch (_error) {
      return;
    } finally {
      setNewsLoading(false);
    }
  }, [newsFetchLimit, resolvedSymbol]);

  const startRefreshJobAndWait = useCallback(
    async (symbolOverride?: string) => {
      const job = await startNewsRefreshJob({
        symbol: symbolOverride || resolvedSymbol || undefined,
        limit: perSourceNewsLimit
      });
      setActiveRefreshJobId(job.jobId);
      setActiveRefreshJob(job);
      setNewsRefreshing(true);
      setNewsRefreshStatus('新闻刷新进度：0% · 任务已提交');
      if (typeof window !== 'undefined') {
        window.sessionStorage.setItem(CONFIG_REFRESH_JOB_STORAGE_KEY, job.jobId);
      }
      return await new Promise<NewsJobStatus>((resolve, reject) => {
        refreshAwaiterRef.current = { resolve, reject };
      });
    },
    [perSourceNewsLimit, resolvedSymbol]
  );

  const ensureNewsForPreview = useCallback(async () => {
    let result = await fetchNews({
      symbol: resolvedSymbol || undefined,
      limit: newsFetchLimit
    });
    const hasDetailedContent = result.items.some((item) =>
      isMeaningfulDetail(normalizeDetail(item.content || ''), item.title)
    );
    if (result.items.length > 0 && hasDetailedContent) {
      setNewsItems(result.items);
      setNewsTotal(result.total);
      return result;
    }
    await startRefreshJobAndWait(resolvedSymbol || undefined);
    result = await fetchNews({
      symbol: resolvedSymbol || undefined,
      limit: newsFetchLimit
    });
    setNewsItems(result.items);
    setNewsTotal(result.total);
    setSelectedNewsId(result.items[0]?.id ?? null);
    return result;
  }, [newsFetchLimit, resolvedSymbol, startRefreshJobAndWait]);

  const refreshRuntimeSnapshot = useCallback(
    async (showStatus: boolean) => {
      if (!resolvedSymbol) {
        setSnapshotStatus('请先配置或输入有效 symbol。');
        return { marketData: null, positionData: null } as const;
      }
      setSnapshotLoading(true);
      if (showStatus) {
        setSnapshotStatus('正在从主程序拉取市场与持仓数据…');
      }
      try {
        const snapshot = await fetchNewsLlmRuntimeSnapshot(resolvedSymbol);
        setConfig((prev) => ({
          ...prev,
          marketData: snapshot.marketData,
          positionData: snapshot.positionData
        }));
        setMarketDataView(formatJson(snapshot.marketData));
        setPositionDataView(formatJson(snapshot.positionData));
        if (showStatus) {
          setSnapshotStatus('已更新最新市场与持仓数据。');
        }
        return snapshot;
      } catch (err) {
        const message = err instanceof Error ? err.message : '更新市场与持仓数据失败';
        setSnapshotStatus(message);
        return { marketData: null, positionData: null } as const;
      } finally {
        setSnapshotLoading(false);
      }
    },
    [resolvedSymbol]
  );

  const refreshNewsWithIngestion = useCallback(async () => {
    setNewsRefreshStatus('正在同步配置并创建刷新任务…');
    try {
      const saved = await saveNewsLlmConfig(config);
      setConfig(saved.config ?? config);
      await startRefreshJobAndWait(resolvedSymbol || undefined);
      await refreshNews();
      setNewsRefreshStatus('新闻刷新完成，已重新拉取最新列表。');
    } catch (err) {
      setNewsRefreshStatus(err instanceof Error ? err.message : '刷新新闻失败');
    }
  }, [config, refreshNews, resolvedSymbol, startRefreshJobAndWait]);

  const sendNewsToAi = useCallback(async () => {
    setNewsAiRunning(true);
    setNewsAiStatus('正在提交 AI 情绪评估任务…');
    try {
      const job = await startNewsSentimentJob({
        symbol: resolvedSymbol || undefined,
        limit: newsFetchLimit
      });
      setActiveSentimentJobId(job.jobId);
      setNewsAiStatus('AI评估进度：0% · 任务已提交');
      if (typeof window !== 'undefined') {
        window.sessionStorage.setItem(CONFIG_SENTIMENT_JOB_STORAGE_KEY, job.jobId);
      }
    } catch (err) {
      setNewsAiStatus(err instanceof Error ? err.message : 'AI 评估失败');
      setNewsAiRunning(false);
    }
  }, [newsFetchLimit, resolvedSymbol]);

  useEffect(() => {
    void refreshConfig();
  }, [refreshConfig]);

  useEffect(() => {
    void refreshStrategyResources();
  }, [refreshStrategyResources]);

  useEffect(() => {
    void refreshNews();
  }, [refreshNews]);

  useEffect(() => {
    const restoreJobState = async () => {
      try {
        const storedRefreshJobId = typeof window !== 'undefined'
          ? window.sessionStorage.getItem(CONFIG_REFRESH_JOB_STORAGE_KEY)
          : null;
        const storedSentimentJobId = typeof window !== 'undefined'
          ? window.sessionStorage.getItem(CONFIG_SENTIMENT_JOB_STORAGE_KEY)
          : null;
        let refreshJob = storedRefreshJobId ? await fetchNewsJob(storedRefreshJobId).catch(() => null) : null;
        let sentimentJob = storedSentimentJobId ? await fetchNewsJob(storedSentimentJobId).catch(() => null) : null;
        if (!refreshJob || !sentimentJob) {
          const recentJobs = await listRecentNewsJobs(20).catch(() => []);
          if (!refreshJob) {
            refreshJob = recentJobs.find(
              (entry) => entry.jobType === 'refresh' && entry.status !== 'completed' && entry.status !== 'failed'
            ) ?? null;
          }
          if (!sentimentJob) {
            sentimentJob = recentJobs.find(
              (entry) => entry.jobType === 'sentiment' && entry.status !== 'completed' && entry.status !== 'failed'
            ) ?? null;
          }
        }
        if (refreshJob) {
          setActiveRefreshJobId(refreshJob.jobId);
          setActiveRefreshJob(refreshJob);
          setNewsRefreshing(refreshJob.status !== 'completed' && refreshJob.status !== 'failed');
          setNewsRefreshStatus(`新闻刷新进度：${formatRefreshProgress(refreshJob)}`);
          if (typeof window !== 'undefined') {
            window.sessionStorage.setItem(CONFIG_REFRESH_JOB_STORAGE_KEY, refreshJob.jobId);
          }
        } else if (typeof window !== 'undefined') {
          window.sessionStorage.removeItem(CONFIG_REFRESH_JOB_STORAGE_KEY);
        }
        if (sentimentJob) {
          setActiveSentimentJobId(sentimentJob.jobId);
          setNewsAiRunning(sentimentJob.status !== 'completed' && sentimentJob.status !== 'failed');
          setNewsAiStatus(`AI评估进度：${Math.round(sentimentJob.progress * 100)}% · ${sentimentJob.message || sentimentJob.status || '处理中'}`);
          if (typeof window !== 'undefined') {
            window.sessionStorage.setItem(CONFIG_SENTIMENT_JOB_STORAGE_KEY, sentimentJob.jobId);
          }
        } else if (typeof window !== 'undefined') {
          window.sessionStorage.removeItem(CONFIG_SENTIMENT_JOB_STORAGE_KEY);
        }
      } catch {
        return;
      }
    };
    void restoreJobState();
  }, []);

  useEffect(() => {
    setConfig((prev) => {
      const nextBindings = reconcileStrategyBindings(prev.symbols, prev.strategyBindings ?? []);
      if (JSON.stringify(nextBindings) === JSON.stringify(prev.strategyBindings ?? [])) {
        return prev;
      }
      return {
        ...prev,
        strategyBindings: nextBindings
      };
    });
  }, [config.symbols]);

  useEffect(() => {
    activeRefreshJobIdRef.current = activeRefreshJobId;
  }, [activeRefreshJobId]);

  useEffect(() => {
    activeSentimentJobIdRef.current = activeSentimentJobId;
  }, [activeSentimentJobId]);

  useEffect(() => {
    refreshNewsRef.current = refreshNews;
  }, [refreshNews]);

  const updateSymbol = (index: number, updates: Partial<NewsLlmConfig['symbols'][number]>) => {
    setConfig((prev) => {
      const next = [...prev.symbols];
      const merged = { ...next[index], ...updates };
      const normalizedSymbol = merged.symbol.trim().toUpperCase();
      const incomingAliases = Array.isArray(merged.aliases) ? merged.aliases : [];
      const defaultAliases = DEFAULT_SYMBOL_ALIASES[normalizedSymbol] ?? [];
      const aliasSet = new Set<string>();
      for (const token of [...defaultAliases, ...incomingAliases]) {
        const normalized = token.trim().toUpperCase();
        if (!normalized || normalized === normalizedSymbol) {
          continue;
        }
        aliasSet.add(normalized);
      }
      next[index] = {
        ...merged,
        symbol: normalizedSymbol || merged.symbol,
        aliases: Array.from(aliasSet)
      };
      return { ...prev, symbols: next };
    });
  };

  const updateScheduleWindow = (startNy: string, endNy: string) => {
    setConfig((prev) => ({
      ...prev,
      scheduleStartTimeUtc: nyToUtcClock(startNy, prev.scheduleStartTimeUtc || '13:00'),
      scheduleEndTimeUtc: nyToUtcClock(endNy, prev.scheduleEndTimeUtc || '23:00')
    }));
  };

  const addSymbol = () => {
    setConfig((prev) => ({
      ...prev,
      symbols: [...prev.symbols, { symbol: '', aliases: [], intervalSeconds: 1800, enabled: true }]
    }));
  };

  const removeSymbol = (index: number) => {
    setConfig((prev) => ({
      ...prev,
      symbols: prev.symbols.filter((_, idx) => idx !== index)
    }));
  };

  const updateStrategyBinding = (symbol: string, updates: Partial<NewsLlmStrategyBinding>) => {
    const normalizedSymbol = symbol.trim().toUpperCase();
    setConfig((prev) => ({
      ...prev,
      strategyBindings: reconcileStrategyBindings(
        prev.symbols,
        (prev.strategyBindings ?? []).map((entry) =>
          entry.symbol === normalizedSymbol ? { ...entry, ...updates, symbol: normalizedSymbol } : entry
        )
      )
    }));
  };

  const persistBindingConfig = async (
    nextBindings: NewsLlmStrategyBinding[],
    successMessage: string
  ) => {
    const payload: NewsLlmConfig = {
      ...config,
      strategyBindings: nextBindings
    };
    const response = await saveNewsLlmConfig(payload);
    const nextConfig = response.config ?? payload;
    setConfig(nextConfig);
    lastSavedBindingSnapshotRef.current = JSON.stringify(nextConfig.strategyBindings ?? []);
    setBindingStatus(successMessage);
  };

  const bindExistingStrategy = async (symbol: string) => {
    const normalizedSymbol = symbol.trim().toUpperCase();
    const binding = config.strategyBindings.find((entry) => entry.symbol === normalizedSymbol);
    if (!binding?.strategyId) {
      setBindingStatus(`请先为 ${normalizedSymbol} 选择一个策略实例。`);
      return;
    }
    const matched = newsTradeStrategies.find((entry) => entry.id === binding.strategyId);
    if (!matched) {
      setBindingStatus(`未找到 ${normalizedSymbol} 对应的策略实例，请刷新后重试。`);
      return;
    }
    setBindingLoadingSymbol(normalizedSymbol);
    try {
      const nextBindings = reconcileStrategyBindings(
        config.symbols,
        (config.strategyBindings ?? []).map((entry) =>
          entry.symbol === normalizedSymbol
            ? {
                ...entry,
                strategyName: matched.name,
                templateId: matched.templateId ?? matched.strategyType ?? 'news_llm_trade',
                lastBoundAt: new Date().toISOString()
              }
            : entry
        )
      );
      await persistBindingConfig(nextBindings, `已绑定 ${normalizedSymbol} -> ${matched.name}。`);
    } catch (err) {
      setBindingStatus(err instanceof Error ? err.message : `绑定 ${normalizedSymbol} 失败`);
    } finally {
      setBindingLoadingSymbol(null);
    }
  };

  const createAndBindStrategy = async (symbol: string) => {
    const normalizedSymbol = symbol.trim().toUpperCase();
    const binding = config.strategyBindings.find((entry) => entry.symbol === normalizedSymbol) ?? createDefaultBinding(normalizedSymbol);
    setBindingLoadingSymbol(normalizedSymbol);
    setBindingStatus(`正在为 ${normalizedSymbol} 创建策略实例…`);
    try {
      const created = await createNewsTradeStrategy({
        symbol: normalizedSymbol,
        defaultQuantity: binding.defaultQuantity,
        autoStart: binding.autoStart,
        strategyName: binding.strategyName?.trim() || `News LLM ${normalizedSymbol}`
      });
      await refreshStrategyResources();
      const nextBindings = reconcileStrategyBindings(
        config.symbols,
        (config.strategyBindings ?? []).map((entry) =>
          entry.symbol === normalizedSymbol
            ? {
                ...entry,
                strategyId: created.id,
                strategyName: created.name,
                templateId: created.templateId ?? created.strategyType ?? 'news_llm_trade',
                lastBoundAt: new Date().toISOString()
              }
            : entry
        )
      );
      await persistBindingConfig(nextBindings, `已创建并绑定 ${normalizedSymbol} -> ${created.name}。`);
    } catch (err) {
      setBindingStatus(err instanceof Error ? err.message : `创建 ${normalizedSymbol} 策略失败`);
    } finally {
      setBindingLoadingSymbol(null);
    }
  };

  const updateSource = (index: number, updates: Partial<NewsLlmSourceConfig>) => {
    setConfig((prev) => {
      const next = [...prev.sources];
      next[index] = { ...next[index], ...updates };
      return { ...prev, sources: next };
    });
  };

  const addCustomSource = () => {
    const suffix = Math.random().toString(16).slice(2, 8);
    setConfig((prev) => ({
      ...prev,
      sources: [
        ...prev.sources,
        {
          sourceId: `custom-${suffix}`,
          name: 'marketwatch',
          type: 'url_template',
          enabled: true,
          limitPerSymbol: 20,
          providers: [],
          urlTemplate: 'https://www.marketwatch.com/search?q={{symbol}}'
        }
      ]
    }));
  };

  const removeSource = (index: number) => {
    setConfig((prev) => ({
      ...prev,
      sources: prev.sources.filter((_, idx) => idx !== index)
    }));
  };

  const ibProviderOptions = useCallback((source: NewsLlmSourceConfig) => {
    const configured = source.providers
      .map((item) => item.trim().toUpperCase())
      .filter((item) => item.length > 0);
    return [IB_PROVIDER_ALL_VALUE, ...Array.from(new Set(configured))];
  }, []);

  const ibProviderSelection = useCallback((source: NewsLlmSourceConfig) => {
    return source.providers.length === 0 ? [IB_PROVIDER_ALL_VALUE] : source.providers;
  }, []);

  const updateIbProviders = useCallback(
    (index: number, selectedOptions: HTMLOptionsCollection) => {
      const selected = Array.from(selectedOptions)
        .filter((option) => option.selected)
        .map((option) => option.value);
      if (selected.includes(IB_PROVIDER_ALL_VALUE) || selected.length === 0) {
        updateSource(index, { providers: [] });
        return;
      }
      updateSource(index, {
        providers: selected
          .map((item) => item.trim().toUpperCase())
          .filter((item) => item.length > 0)
      });
    },
    []
  );

  const updatePrompt = (index: number, updates: Partial<NewsLlmPromptTemplate>) => {
    setConfig((prev) => {
      const next = [...prev.prompts];
      next[index] = { ...next[index], ...updates, updatedAt: new Date().toISOString() };
      return { ...prev, prompts: next };
    });
  };

  const applyTemplatePreset = (index: number, mode: 'sentiment' | 'trade') => {
    updatePrompt(index, {
      template: mode === 'sentiment' ? SENTIMENT_TEMPLATE_CONTENT : TRADE_TEMPLATE_CONTENT
    });
  };

  const addPrompt = () => {
    const nextPrompt = createPromptTemplate();
    setConfig((prev) => ({
      ...prev,
      prompts: [...prev.prompts, nextPrompt],
      activePromptId: prev.activePromptId ?? nextPrompt.id
    }));
  };

  const removePrompt = (index: number) => {
    setConfig((prev) => {
      const next = prev.prompts.filter((_, idx) => idx !== index);
      const removed = prev.prompts[index];
      const nextActive = prev.activePromptId === removed?.id ? next[0]?.id ?? null : prev.activePromptId;
      return { ...prev, prompts: next, activePromptId: nextActive };
    });
  };

  const handleSave = async () => {
    setSaving(true);
    setError(null);
    setSuccess(null);
    try {
      const payload: NewsLlmConfig = {
        ...config
      };
      const response = await saveNewsLlmConfig(payload);
      setConfig(response.config ?? payload);
      lastSavedBindingSnapshotRef.current = JSON.stringify((response.config ?? payload).strategyBindings ?? []);
      setMarketDataView(formatJson((response.config ?? payload).marketData ?? null));
      setPositionDataView(formatJson((response.config ?? payload).positionData ?? null));
      setSuccess('配置已保存并同步。');
    } catch (err) {
      setError(err instanceof Error ? err.message : '保存失败');
    } finally {
      setSaving(false);
    }
  };

  const handleSavePrompt = async (promptId: string) => {
    setSaving(true);
    setError(null);
    setSuccess(null);
    try {
      const response = await saveNewsLlmConfig(config);
      setConfig(response.config ?? config);
      lastSavedBindingSnapshotRef.current = JSON.stringify((response.config ?? config).strategyBindings ?? []);
      setMarketDataView(formatJson((response.config ?? config).marketData ?? null));
      setPositionDataView(formatJson((response.config ?? config).positionData ?? null));
      const savedPrompt = (response.config ?? config).prompts.find((entry) => entry.id === promptId);
      setSuccess(`模板已保存：${savedPrompt?.name ?? promptId}`);
    } catch (err) {
      setError(err instanceof Error ? err.message : '保存模板失败');
    } finally {
      setSaving(false);
    }
  };

  const runPromptTest = async (runLlm: boolean) => {
    setTestStatus(runLlm ? '正在准备数据并调用 AI 测试…' : '正在自动补齐真实数据并生成模板预览…');
    try {
      const saved = await saveNewsLlmConfig(config);
      setConfig(saved.config ?? config);
      const latestNews = await ensureNewsForPreview();
      const snapshot = await refreshRuntimeSnapshot(false);
      const result = await testNewsLlmPrompt({
        promptId: config.activePromptId,
        symbol: resolvedSymbol || undefined,
        maxNewsItems: promptNewsLimit,
        runLlm,
        marketData: snapshot.marketData ?? config.marketData,
        positionData: snapshot.positionData ?? config.positionData
      });
      applyTestResult(result, runLlm, latestNews.items.length);
    } catch (err) {
      setTestStatus(err instanceof Error ? err.message : '测试失败');
    }
  };

  const applyTestResult = (result: NewsLlmTestResult, runLlm: boolean, newsCount: number) => {
    setPreviewPrompt(result.renderedPrompt ?? result.responseSnippet ?? '');
    setPreviewAttachments(result.attachments ?? {});
    setTestResponse(parseLooseJson(result.llmResponse ?? null));
    if (result.ok) {
      setTestStatus(
        runLlm
          ? `测试成功：已发送真实请求并返回结果。当前已装载 ${newsCount} 条新闻、市场快照与持仓快照。`
          : `预览完成：已自动补齐 ${newsCount} 条新闻，并填充市场/持仓快照。`
      );
      return;
    }
    setTestStatus(`测试失败：${result.message}`);
  };

  useEffect(() => {
    const subscription = subscribeToNewsEvents({
      topics: ['news_service.jobs'],
      onEvent: (event) => {
        if (event.channel !== 'news_service.jobs') {
          return;
        }
        const payload = event.payload as Record<string, unknown>;
        const jobId = typeof payload.job_id === 'string' ? payload.job_id : '';
        const status = typeof payload.status === 'string' ? payload.status : '';
        const message = typeof payload.message === 'string' ? payload.message : '';
        const progress = typeof payload.progress === 'number' ? payload.progress : 0;
        const summary = `${Math.round(progress * 100)}% · ${message || status || '处理中'}`;
        const jobSnapshot: NewsJobStatus = {
          jobId,
          jobType: typeof payload.job_type === 'string' ? payload.job_type : 'refresh',
          status,
          symbol: typeof payload.symbol === 'string' ? payload.symbol : undefined,
          limit: typeof payload.limit === 'number' ? payload.limit : 20,
          progress,
          processed: typeof payload.processed === 'number' ? payload.processed : 0,
          total: typeof payload.total === 'number' ? payload.total : 0,
          message,
          result:
            payload.result && typeof payload.result === 'object'
              ? (payload.result as Record<string, unknown>)
              : {},
          createdAt: typeof payload.created_at === 'string' ? payload.created_at : new Date().toISOString(),
          updatedAt: typeof payload.updated_at === 'string' ? payload.updated_at : new Date().toISOString()
        };

        const currentSentimentJobId = activeSentimentJobIdRef.current;
        const currentRefreshJobId = activeRefreshJobIdRef.current;

        if (currentRefreshJobId && jobId === currentRefreshJobId) {
          setActiveRefreshJob(jobSnapshot);
          setNewsRefreshStatus(`新闻刷新进度：${formatRefreshProgress(jobSnapshot)}`);
          if (status === 'completed') {
            setActiveRefreshJobId(null);
            setNewsRefreshing(false);
            if (typeof window !== 'undefined') {
              window.sessionStorage.removeItem(CONFIG_REFRESH_JOB_STORAGE_KEY);
            }
            const resolver = refreshAwaiterRef.current.resolve;
            refreshAwaiterRef.current = { resolve: null, reject: null };
            if (resolver) {
              resolver(jobSnapshot);
            }
            void refreshNewsRef.current();
          } else if (status === 'failed') {
            setActiveRefreshJobId(null);
            setNewsRefreshing(false);
            if (typeof window !== 'undefined') {
              window.sessionStorage.removeItem(CONFIG_REFRESH_JOB_STORAGE_KEY);
            }
            const rejecter = refreshAwaiterRef.current.reject;
            refreshAwaiterRef.current = { resolve: null, reject: null };
            if (rejecter) {
              rejecter(new Error(message || '刷新新闻失败'));
            }
            setNewsRefreshStatus(message || '刷新新闻失败');
          }
        }

        if (currentSentimentJobId && jobId === currentSentimentJobId) {
          setNewsAiStatus(`AI评估进度：${summary}`);
          if (status === 'completed') {
            const scored = Number(payload.scored ?? payload.processed ?? 0);
            const total = Number(payload.total ?? 0);
            setActiveSentimentJobId(null);
            setNewsAiRunning(false);
            if (typeof window !== 'undefined') {
              window.sessionStorage.removeItem(CONFIG_SENTIMENT_JOB_STORAGE_KEY);
            }
            setNewsAiStatus(`AI 评估完成：已评估 ${scored}/${total} 条，已同步情绪标签。`);
            void refreshNewsRef.current();
          } else if (status === 'failed') {
            setActiveSentimentJobId(null);
            setNewsAiRunning(false);
            if (typeof window !== 'undefined') {
              window.sessionStorage.removeItem(CONFIG_SENTIMENT_JOB_STORAGE_KEY);
            }
            setNewsAiStatus(message || 'AI 评估失败');
          }
        }
      },
      onClose: () => {
        if (activeRefreshJobIdRef.current) {
          const rejecter = refreshAwaiterRef.current.reject;
          refreshAwaiterRef.current = { resolve: null, reject: null };
          setActiveRefreshJobId(null);
          setActiveRefreshJob(null);
          setNewsRefreshing(false);
          rejecter?.(new Error('任务推送连接已断开，请重试新闻刷新。'));
          setNewsRefreshStatus('任务推送连接已断开，请重试新闻刷新。');
        }
        if (activeSentimentJobIdRef.current) {
          setNewsAiStatus('任务推送连接已断开，请重试 AI 评估。');
        }
      }
    });
    return () => {
      subscription.dispose();
    };
  }, []);

  const refreshMetrics = useMemo(() => getRefreshMetrics(activeRefreshJob), [activeRefreshJob]);
  const failedSources = useMemo(() => getFailedSourceDetails(activeRefreshJob), [activeRefreshJob]);

  return (
    <div className={layoutStyles.page}>
      <PageHeader
        title="News LLM Trade"
        description="配置与测试：模板、新闻明细和真实数据回放在同一页面完成。"
        actions={[
          {
            label: loading ? '刷新中…' : '刷新配置',
            variant: 'outline',
            onClick: refreshConfig,
            disabled: loading
          }
        ]}
      />
      <div className={styles.pageContent}>
        <section className={styles.panel}>
          <div className={styles.sectionHeader}>
            <div>
              <h2 className={styles.sectionTitle}>订阅标的与抓取频率</h2>
              <div className={styles.sectionHint}>symbol 单独维护；每个启用 symbol 会按下方启用的新闻来源分别订阅或抓取。推荐把指数统一订阅为一个主 symbol，例如 NQ，并在 Alias 中一次性补齐 QQQ / NDQ / NASDAQ。</div>
            </div>
            <div className={styles.buttonRow}>
              <button type="button" className={styles.secondaryButton} onClick={addSymbol}>
                新增标的
              </button>
              <button type="button" className={styles.primaryButton} onClick={handleSave} disabled={saving}>
                {saving ? '保存中…' : '保存配置'}
              </button>
            </div>
          </div>
          <div className={styles.cardGrid}>
            <div className={styles.card}>
              <div className={styles.field}>
                <label className={styles.label}>启动时间（纽约）</label>
                <input
                  type="time"
                  className={styles.input}
                  value={utcToNyClock(config.scheduleStartTimeUtc || '13:00')}
                  onChange={(event) =>
                    updateScheduleWindow(
                      event.target.value,
                      utcToNyClock(config.scheduleEndTimeUtc || '23:00')
                    )
                  }
                />
              </div>
              <div className={styles.fieldHint}>
                定时任务仅在该纽约时间窗口内触发。保存时会自动转换并写入 UTC。
              </div>
            </div>
            <div className={styles.card}>
              <div className={styles.field}>
                <label className={styles.label}>结束时间（纽约）</label>
                <input
                  type="time"
                  className={styles.input}
                  value={utcToNyClock(config.scheduleEndTimeUtc || '23:00')}
                  onChange={(event) =>
                    updateScheduleWindow(
                      utcToNyClock(config.scheduleStartTimeUtc || '13:00'),
                      event.target.value
                    )
                  }
                />
              </div>
              <div className={styles.fieldHint}>
                当前保存 UTC：{config.scheduleStartTimeUtc || '13:00'} - {config.scheduleEndTimeUtc || '23:00'}
              </div>
            </div>
            {config.symbols.map((item, index) => (
              <div key={index} className={styles.card}>
                <div className={styles.field}>
                  <label className={styles.label}>Symbol</label>
                  <input
                    className={styles.input}
                    value={item.symbol}
                    onChange={(event) => updateSymbol(index, { symbol: event.target.value })}
                    placeholder="AAPL / NVDA"
                  />
                </div>
                <div className={styles.field}>
                  <label className={styles.label}>同义 Symbol / Alias</label>
                  <input
                    className={styles.input}
                    value={item.aliases.join(', ')}
                    onChange={(event) =>
                      updateSymbol(index, {
                        aliases: event.target.value
                          .split(',')
                          .map((entry) => entry.trim().toUpperCase())
                          .filter((entry) => entry.length > 0)
                      })
                    }
                    placeholder="QQQ, NDQ, NASDAQ"
                  />
                  <div className={styles.fieldHint}>
                    推荐把同一指数的新闻别名一次性配置好。NQ 默认会补齐 `QQQ / NDQ / NASDAQ`。
                  </div>
                </div>
                <div className={styles.field}>
                  <label className={styles.label}>抓取间隔（分钟）</label>
                  <input
                    type="number"
                    className={styles.input}
                    value={item.intervalSeconds > 0 ? Math.round(item.intervalSeconds / 60) : ''}
                    onChange={(event) =>
                      updateSymbol(index, {
                        intervalSeconds: event.target.value === ''
                          ? 0
                          : Math.max(1, Number(event.target.value)) * 60
                      })
                    }
                    onBlur={() => {
                      if (item.intervalSeconds > 0) {
                        return;
                      }
                      updateSymbol(index, { intervalSeconds: 1800 });
                    }}
                  />
                </div>
                <div className={styles.symbolRow}>
                  <label className={styles.symbolToggle}>
                    <input
                      type="checkbox"
                      checked={item.enabled}
                      onChange={(event) => updateSymbol(index, { enabled: event.target.checked })}
                    />
                    启用订阅
                  </label>
                  <button
                    type="button"
                    className={styles.secondaryButton}
                    onClick={() => removeSymbol(index)}
                  >
                    移除
                  </button>
                </div>
              </div>
            ))}
          </div>
          {config.symbols.length === 0 ? (
            <div className={styles.sectionHint}>暂无订阅标的，请点击“新增标的”添加。</div>
          ) : null}
          {success ? <div className={`${styles.statusMessage} ${styles.statusSuccess}`}>{success}</div> : null}
          {error ? <div className={`${styles.statusMessage} ${styles.statusError}`}>{error}</div> : null}
        </section>

        <section className={styles.panel}>
          <div className={styles.sectionHeader}>
            <div>
              <h2 className={styles.sectionTitle}>策略绑定</h2>
              <div className={styles.sectionHint}>每个 symbol 绑定独立的 `news_llm_trade` 策略。创建时会自动写入 `symbol_whitelist` 和默认下单数量，确保新闻信号只落到对应策略。</div>
            </div>
            <div className={styles.buttonRow}>
              <button type="button" className={styles.secondaryButton} onClick={() => { void refreshStrategyResources(); }}>
                刷新策略列表
              </button>
            </div>
          </div>
          {config.strategyBindings.length === 0 ? (
            <div className={styles.sectionHint}>请先在上方新增并保存 symbol，再为每个 symbol 绑定策略。</div>
          ) : (
            <div className={styles.bindingGrid}>
              {config.strategyBindings.map((binding) => {
                const matchedStrategy = newsTradeStrategies.find((entry) => entry.id === binding.strategyId);
                return (
                  <div key={binding.symbol} className={styles.bindingCard}>
                    <div className={styles.bindingHeader}>
                      <div>
                        <div className={styles.logCardTitle}>{binding.symbol}</div>
                        <div className={styles.bindingMeta}>
                          <span>模板：{binding.templateId ?? 'news_llm_trade'}</span>
                          <span>最近绑定：{formatTimestamp(binding.lastBoundAt)}</span>
                        </div>
                      </div>
                      <span className={`${styles.badge} ${binding.strategyId ? styles.badge : styles.badgeMuted}`}>
                        {binding.strategyId ? '已绑定' : '未绑定'}
                      </span>
                    </div>
                    <div className={styles.formGrid}>
                      <div className={styles.field}>
                        <label className={styles.label}>策略名称</label>
                        <input
                          className={styles.input}
                          value={binding.strategyName ?? `News LLM ${binding.symbol}`}
                          onChange={(event) => updateStrategyBinding(binding.symbol, { strategyName: event.target.value })}
                        />
                      </div>
                      <div className={styles.field}>
                        <label className={styles.label}>默认数量</label>
                        <input
                          type="number"
                          min={1}
                          className={styles.input}
                          value={binding.defaultQuantity}
                          onChange={(event) =>
                            updateStrategyBinding(binding.symbol, {
                              defaultQuantity: Math.max(1, Number(event.target.value) || 1)
                            })
                          }
                        />
                      </div>
                      <div className={styles.field}>
                        <label className={styles.label}>绑定现有策略</label>
                        <select
                          className={styles.select}
                          value={binding.strategyId ?? ''}
                          onChange={(event) =>
                            updateStrategyBinding(binding.symbol, {
                              strategyId: event.target.value || null,
                              strategyName:
                                newsTradeStrategies.find((entry) => entry.id === event.target.value)?.name ?? binding.strategyName,
                              templateId: 'news_llm_trade'
                            })
                          }
                        >
                          <option value="">未选择</option>
                          {newsTradeStrategies.map((entry) => (
                            <option key={entry.id} value={entry.id}>
                              {entry.name} ({entry.id})
                            </option>
                          ))}
                        </select>
                      </div>
                    </div>
                    <div className={styles.bindingMeta}>
                      <span>当前实例：{matchedStrategy?.name ?? binding.strategyName ?? '—'}</span>
                      <span>ID：{binding.strategyId ?? '—'}</span>
                      <span>可用模板：{strategyTemplates.some((entry) => entry.identifier === 'news_llm_trade') ? 'news_llm_trade' : '未发现 news_llm_trade 模板'}</span>
                    </div>
                    <div className={styles.symbolRow}>
                      <label className={styles.symbolToggle}>
                        <input
                          type="checkbox"
                          checked={binding.enabled}
                          onChange={(event) => updateStrategyBinding(binding.symbol, { enabled: event.target.checked })}
                        />
                        启用绑定
                      </label>
                      <label className={styles.symbolToggle}>
                        <input
                          type="checkbox"
                          checked={binding.autoStart}
                          onChange={(event) => updateStrategyBinding(binding.symbol, { autoStart: event.target.checked })}
                        />
                        创建后自动启动
                      </label>
                    </div>
                    <div className={styles.buttonRow}>
                      <button
                        type="button"
                        className={styles.secondaryButton}
                        onClick={() => { void createAndBindStrategy(binding.symbol); }}
                        disabled={bindingLoadingSymbol === binding.symbol}
                      >
                        {bindingLoadingSymbol === binding.symbol ? '创建中…' : '创建并绑定策略'}
                      </button>
                      <button
                        type="button"
                        className={styles.primaryButton}
                        onClick={() => { void bindExistingStrategy(binding.symbol); }}
                      >
                        绑定现有策略
                      </button>
                    </div>
                  </div>
                );
              })}
            </div>
          )}
          {bindingStatus ? <div className={styles.sectionHint}>{bindingStatus}</div> : null}
        </section>

        <section className={styles.panel}>
          <div className={styles.sectionHeader}>
            <div>
              <h2 className={styles.sectionTitle}>新闻来源</h2>
              <div className={styles.sectionHint}>默认全部选中。每个来源的条数限制独立生效，不是总数共享；symbol 与来源分开维护。</div>
            </div>
            <div className={styles.buttonRow}>
              <button type="button" className={styles.secondaryButton} onClick={addCustomSource}>
                新增 URL 来源
              </button>
              <button type="button" className={styles.primaryButton} onClick={handleSave} disabled={saving}>
                {saving ? '保存中…' : '保存来源配置'}
              </button>
            </div>
          </div>
          <div className={styles.payloadStack}>
            <div className={styles.payloadSection}>
              <div className={styles.payloadLabel}>有效 URL 占位符</div>
              <div className={styles.payloadStack}>
                {SOURCE_PLACEHOLDER_HELP.map((entry) => (
                  <div key={entry.token} className={styles.sectionHint}>
                    <strong>{entry.token}</strong>：{entry.description}
                  </div>
                ))}
              </div>
            </div>
          </div>
          {config.sources.length === 0 ? (
            <div className={styles.sectionHint}>暂无新闻来源。</div>
          ) : (
            <div className={styles.cardGrid}>
              {config.sources.map((source, index) => (
                <div key={source.sourceId} className={styles.card}>
                  <div className={styles.field}>
                    <label className={styles.label}>来源名称</label>
                    <input
                      className={styles.input}
                      value={source.name}
                      onChange={(event) => updateSource(index, { name: event.target.value })}
                    />
                  </div>
                  <div className={styles.field}>
                    <label className={styles.label}>来源类型</label>
                    <input className={styles.input} value={source.type} disabled />
                  </div>
                  <div className={styles.field}>
                    <label className={styles.label}>每个来源每个 symbol 条数</label>
                    <input
                      type="number"
                      className={styles.input}
                      value={source.limitPerSymbol}
                      onChange={(event) =>
                        updateSource(index, { limitPerSymbol: Math.max(1, Number(event.target.value) || 20) })
                      }
                    />
                  </div>
                  {source.type === 'ib' ? (
                    <Fragment>
                      <div className={styles.field}>
                        <label className={styles.label}>IB Providers</label>
                        <select
                          className={styles.multiSelect}
                          multiple
                          value={ibProviderSelection(source)}
                          onChange={(event) => updateIbProviders(index, event.target.options)}
                        >
                          {ibProviderOptions(source).map((provider) => (
                            <option key={provider} value={provider}>
                              {provider === IB_PROVIDER_ALL_VALUE ? '全部已开通 Providers' : provider}
                            </option>
                          ))}
                        </select>
                      </div>
                      <div className={styles.sectionHint}>
                        默认选择“全部已开通 Providers”。当前页面尚未接入 IB provider 自动发现；如需限制到部分 provider，需要先把 provider 列表写入配置。
                      </div>
                    </Fragment>
                  ) : (
                    <Fragment>
                      <div className={styles.field}>
                        <label className={styles.label}>URL 模板</label>
                        <input
                          className={styles.input}
                          value={source.urlTemplate ?? ''}
                          onChange={(event) => updateSource(index, { urlTemplate: event.target.value })}
                          placeholder="https://www.marketwatch.com/search?q={{symbol}}"
                        />
                      </div>
                      <div className={styles.sectionHint}>
                        可用占位符：`{'{{symbol}}'}` 表示原始标的；`{'{{query}}'}` 表示扩展搜索词。
                      </div>
                    </Fragment>
                  )}
                  <div className={styles.symbolRow}>
                    <label className={styles.symbolToggle}>
                      <input
                        type="checkbox"
                        checked={source.enabled}
                        onChange={(event) => updateSource(index, { enabled: event.target.checked })}
                      />
                      启用来源
                    </label>
                    {source.sourceId !== 'ib' && source.sourceId !== 'google-news' ? (
                      <button
                        type="button"
                        className={styles.secondaryButton}
                        onClick={() => removeSource(index)}
                      >
                        移除
                      </button>
                    ) : null}
                  </div>
                </div>
              ))}
            </div>
          )}
        </section>

        <section className={styles.panel}>
          <div className={styles.sectionHeader}>
            <div>
              <h2 className={styles.sectionTitle}>Prompt 模板管理</h2>
              <div className={styles.sectionHint}>维护模板内容并指定当前使用模板。</div>
            </div>
            <button type="button" className={styles.secondaryButton} onClick={addPrompt}>
              新增模板
            </button>
          </div>
          {config.prompts.length === 0 ? (
            <div className={styles.sectionHint}>暂无模板，请点击“新增模板”创建。</div>
          ) : (
            <div className={styles.cardGrid}>
              {config.prompts.map((prompt, index) => (
                <div key={prompt.id} className={styles.card}>
                  <div className={styles.field}>
                    <label className={styles.label}>模板名称</label>
                    <input
                      className={styles.input}
                      value={prompt.name}
                      onChange={(event) => updatePrompt(index, { name: event.target.value })}
                    />
                  </div>
                  <div className={styles.field}>
                    <label className={styles.label}>模板内容</label>
                    <textarea
                      className={styles.textarea}
                      value={prompt.template}
                      onChange={(event) => updatePrompt(index, { template: event.target.value })}
                    />
                  </div>
                  <div className={styles.sectionHint}>更新时间：{prompt.updatedAt ? new Date(prompt.updatedAt).toLocaleString() : '—'}</div>
                  <div className={styles.buttonRow}>
                    <button
                      type="button"
                      className={styles.secondaryButton}
                      onClick={() => applyTemplatePreset(index, 'sentiment')}
                    >
                      批量情绪模板
                    </button>
                    <button
                      type="button"
                      className={styles.secondaryButton}
                      onClick={() => applyTemplatePreset(index, 'trade')}
                    >
                      交易信号模板
                    </button>
                    <button
                      type="button"
                      className={styles.primaryButton}
                      onClick={() => setConfig((prev) => ({ ...prev, activePromptId: prompt.id }))}
                    >
                      {config.activePromptId === prompt.id ? '当前模板' : '设为当前'}
                    </button>
                    <button
                      type="button"
                      className={styles.secondaryButton}
                      onClick={() => removePrompt(index)}
                    >
                      删除
                    </button>
                    <button
                      type="button"
                      className={`${styles.primaryButton} ${styles.actionButtonPrimary}`}
                      onClick={() => {
                        void handleSavePrompt(prompt.id);
                      }}
                      disabled={saving}
                    >
                      {saving ? '保存中…' : '保存模板'}
                    </button>
                  </div>
                </div>
              ))}
            </div>
          )}
          <div className={styles.field}>
            <label className={styles.label}>测试 Symbol</label>
            <input
              className={styles.input}
              value={testSymbol}
              onChange={(event) => setTestSymbol(event.target.value)}
              placeholder="留空则使用启用列表中的第一个 symbol"
            />
          </div>
          <div className={styles.buttonRow}>
            <button
              type="button"
              className={styles.secondaryButton}
              onClick={() => {
                void runPromptTest(false);
              }}
              disabled={!resolvedSymbol}
            >
              预览真实模板
            </button>
            <button
              type="button"
              className={styles.primaryButton}
              onClick={() => {
                void runPromptTest(true);
              }}
              disabled={!resolvedSymbol}
            >
              发送到 AI 测试
            </button>
            {testStatus ? <span className={styles.sectionHint}>{testStatus}</span> : null}
          </div>
          {newsRefreshStatus ? (
            <div className={styles.progressPanel}>
              <div className={styles.progressTitle}>新闻刷新进度</div>
              <div className={styles.progressSummary}>{newsRefreshStatus}</div>
              <div className={styles.progressGrid}>
                <div className={styles.progressMetric}>
                  <span className={styles.progressMetricLabel}>Symbol</span>
                  <strong>{refreshMetrics.symbol}</strong>
                </div>
                <div className={styles.progressMetric}>
                  <span className={styles.progressMetricLabel}>来源</span>
                  <strong>{refreshMetrics.source}</strong>
                </div>
                <div className={styles.progressMetric}>
                  <span className={styles.progressMetricLabel}>当前来源条数</span>
                  <strong>{refreshMetrics.currentFetched}</strong>
                </div>
                <div className={styles.progressMetric}>
                  <span className={styles.progressMetricLabel}>累计抓取 / 入库</span>
                  <strong>{refreshMetrics.totalFetched} / {refreshMetrics.totalIngested}</strong>
                </div>
                <div className={styles.progressMetric}>
                  <span className={styles.progressMetricLabel}>来源进度</span>
                  <strong>{refreshMetrics.completedSources} / {refreshMetrics.totalSources}</strong>
                </div>
                <div className={styles.progressMetric}>
                  <span className={styles.progressMetricLabel}>剩余时间</span>
                  <strong>{refreshMetrics.eta}</strong>
                </div>
              </div>
              {failedSources.length > 0 ? (
                <div className={styles.failureList}>
                  {failedSources.map((entry) => (
                    <div key={`${entry.sourceName}-${entry.errorClass}`} className={styles.failureItem}>
                      <div className={styles.failureTitle}>{entry.sourceName}</div>
                      <div className={styles.failureText}>{entry.errorClass}: {entry.errorMessage}</div>
                      <div className={styles.failureHint}>建议：{entry.suggestion}</div>
                    </div>
                  ))}
                </div>
              ) : null}
            </div>
          ) : null}
          <div className={styles.field}>
            <label className={styles.label}>当前模板预览（已替换占位符）</label>
            <pre className={styles.codeBlock}>{previewPrompt || activePrompt?.template || '未选择模板'}</pre>
          </div>
          <div className={styles.formGrid}>
            <div className={styles.field}>
              <label className={styles.label}>新闻附件（CSV）</label>
              <pre className={styles.codeBlock}>{previewAttachments['news.csv'] ?? '暂无'}</pre>
            </div>
            <div className={styles.field}>
              <label className={styles.label}>市场数据附件（CSV）</label>
              <pre className={styles.codeBlock}>{previewAttachments['market_data.csv'] ?? '暂无'}</pre>
            </div>
            <div className={styles.field}>
              <label className={styles.label}>持仓附件（CSV）</label>
              <pre className={styles.codeBlock}>{previewAttachments['positions.csv'] ?? '暂无'}</pre>
            </div>
          </div>
          <div className={styles.field}>
            <label className={styles.label}>AI 返回结果</label>
            <pre className={styles.codeBlock}>
              {testResponse ? JSON.stringify(testResponse, null, 2) : '点击“发送到 AI 测试”后展示返回结果'}
            </pre>
          </div>
          <div className={styles.field}>
            <label className={styles.label}>解析后的交易信号</label>
            {previewSignals.length === 0 ? (
              <div className={styles.sectionHint}>点击“发送到 AI 测试”后，会在这里展示标准化交易信号与 Redis 发布载荷。</div>
            ) : (
              <div className={styles.signalCardGrid}>
                {previewSignals.map((signal, index) => (
                  <div key={`${signal.symbol}-${signal.action}-${index}`} className={styles.signalCard}>
                    <div className={styles.signalCardHeader}>
                      <strong>{signal.symbol}</strong>
                      <span className={styles.payloadChip}>{formatActionLabel(signal.action)}</span>
                    </div>
                    <div className={styles.signalMetaRow}>
                      <span>置信度：{signal.confidence != null ? signal.confidence.toFixed(2) : '—'}</span>
                      <span>数量：{signal.qty != null ? signal.qty : '—'}</span>
                      <span>止损：{signal.sl != null ? signal.sl : '—'}</span>
                      <span>止盈：{signal.tp != null ? signal.tp : '—'}</span>
                    </div>
                    <div className={styles.signalReason}>{signal.strategy ?? '—'}</div>
                    <div className={styles.payloadLabel}>发往策略服务的 Redis Pub/Sub 载荷</div>
                    <pre className={styles.codeBlock}>
                      {JSON.stringify(
                        {
                          type: 'news_trade_signal',
                          signal_id: `preview-${index + 1}`,
                          symbol: signal.symbol,
                          action: signal.action,
                          qty: signal.qty,
                          sl: signal.sl,
                          tp: signal.tp,
                          confidence: signal.confidence,
                          prompt_id: config.activePromptId,
                          strategy: signal.strategy,
                          requested_symbol: resolvedSymbol || null
                        },
                        null,
                        2
                      )}
                    </pre>
                  </div>
                ))}
              </div>
            )}
          </div>
        </section>

        <section className={styles.panel}>
          <div className={styles.sectionHeader}>
            <div>
              <h2 className={styles.sectionTitle}>新闻列表（可点击查看详情）</h2>
              <div className={styles.sectionHint}>共 {newsTotal} 条，展示最近 20 条用于模板测试。</div>
            </div>
            <button
              type="button"
              className={styles.secondaryButton}
              onClick={() => {
                void refreshNewsWithIngestion();
              }}
              disabled={newsLoading || newsRefreshing || newsAiRunning}
            >
              {newsRefreshing ? '抓取中…' : newsLoading ? '刷新中…' : '刷新新闻'}
            </button>
            <button
              type="button"
              className={styles.primaryButton}
              onClick={() => {
                void sendNewsToAi();
              }}
              disabled={newsAiRunning || newsRefreshing}
            >
              {newsAiRunning ? 'AI评估中…' : '发送到AI'}
            </button>
          </div>
          {newsRefreshStatus ? <div className={styles.sectionHint}>{newsRefreshStatus}</div> : null}
          {newsAiStatus ? <div className={styles.sectionHint}>{newsAiStatus}</div> : null}
          <div className={styles.tableWrapper}>
            <table className={styles.table}>
              <thead>
                <tr>
                  <th className={styles.columnTime}>
                    <button type="button" className={styles.sortButton} onClick={() => toggleSort('time')}>
                      时间 {newsSortBy === 'time' ? (newsSortOrder === 'desc' ? '↓' : '↑') : ''}
                    </button>
                  </th>
                  {hasVisibleSource ? <th className={styles.columnSource}>来源</th> : null}
                  <th className={styles.columnTitle}>标题</th>
                  <th className={styles.columnSymbol}>Symbol</th>
                  <th className={styles.columnSentiment}>
                    <button type="button" className={styles.sortButton} onClick={() => toggleSort('sentiment')}>
                      情绪评分 {newsSortBy === 'sentiment' ? (newsSortOrder === 'desc' ? '↓' : '↑') : ''}
                    </button>
                  </th>
                  <th className={styles.columnTag}>情绪标签</th>
                </tr>
              </thead>
              <tbody>
                {newsItems.length === 0 && !newsLoading ? (
                  <tr>
                    <td className={styles.emptyCell} colSpan={hasVisibleSource ? 6 : 5}>
                      暂无新闻记录。
                    </td>
                  </tr>
                ) : null}
                {sortedNewsItems.map((item) => {
                  const detail = normalizeDetail(item.content || '');
                  const hasDetail = isMeaningfulDetail(detail, item.title);
                  const isSelected = selectedNewsId === item.id;
                  return (
                    <Fragment key={item.id}>
                      <tr
                        onClick={() => setSelectedNewsId(item.id)}
                        style={{ cursor: 'pointer', opacity: isSelected ? 1 : 0.92 }}
                      >
                        <td className={styles.columnTime}>{formatTimestamp(item.publishedAt)}</td>
                        {hasVisibleSource ? <td className={styles.columnSource}>{item.source ?? '—'}</td> : null}
                        <td className={`${styles.titleCell} ${styles.columnTitle}`}>{item.title}</td>
                        <td className={styles.columnSymbol}>{item.symbols.join(', ')}</td>
                        <td className={styles.columnSentiment}>{item.sentiment.toFixed(3)}</td>
                        <td className={styles.columnTag}>{item.sentimentTag ?? '未评估'}</td>
                      </tr>
                      {isSelected && hasDetail ? (
                        <tr className={styles.detailRow}>
                          <td colSpan={hasVisibleSource ? 6 : 5}>
                            <pre className={styles.inlineDetailContent}>{detail}</pre>
                          </td>
                        </tr>
                      ) : isSelected ? (
                        <tr className={styles.detailRow}>
                          <td colSpan={hasVisibleSource ? 6 : 5}>
                            <div className={styles.sectionHint}>当前新闻还没有抓到正文详情，请先点击“刷新新闻”重新抓取。</div>
                          </td>
                        </tr>
                      ) : null}
                    </Fragment>
                  );
                })}
              </tbody>
            </table>
          </div>
        </section>

        <section className={styles.panel}>
          <div className={styles.sectionHeader}>
            <div>
              <h2 className={styles.sectionTitle}>市场数据与持仓数据（接口快照）</h2>
              <div className={styles.sectionHint}>该区域为主程序接口返回快照，不需要手工编辑。</div>
            </div>
            <button
              type="button"
              className={styles.secondaryButton}
              onClick={() => {
                void refreshRuntimeSnapshot(true);
              }}
              disabled={snapshotLoading}
            >
              {snapshotLoading ? '更新中…' : '更新'}
            </button>
          </div>
          {snapshotStatus ? <div className={styles.sectionHint}>{snapshotStatus}</div> : null}
          <div className={styles.formGrid}>
            <div className={styles.field}>
              <label className={styles.label}>市场数据（只读）</label>
              <pre className={styles.codeBlock}>{marketDataView || '暂无接口数据'}</pre>
            </div>
            <div className={styles.field}>
              <label className={styles.label}>持仓数据（只读）</label>
              <pre className={styles.codeBlock}>{positionDataView || '暂无接口数据'}</pre>
            </div>
          </div>
        </section>

      </div>
    </div>
  );
}

export default NewsLlmTradeConfigPage;
