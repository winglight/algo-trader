import { newsClient, strategyClient } from './api/client';

export interface NewsLlmSymbolConfig {
  symbol: string;
  aliases: string[];
  intervalSeconds: number;
  enabled: boolean;
}

export interface NewsLlmPromptTemplate {
  id: string;
  group?: string;
  name: string;
  template: string;
  updatedAt?: string | null;
}

export interface NewsLlmStrategyBinding {
  symbol: string;
  strategyId?: string | null;
  strategyName?: string | null;
  templateId?: string | null;
  defaultQuantity: number;
  enabled: boolean;
  autoStart: boolean;
  lastBoundAt?: string | null;
}

export interface NewsLlmSourceConfig {
  sourceId: string;
  name: string;
  type: string;
  enabled: boolean;
  limitPerSymbol: number;
  providers: string[];
  urlTemplate?: string | null;
}

export interface NewsLlmConfig {
  symbols: NewsLlmSymbolConfig[];
  sources: NewsLlmSourceConfig[];
  scheduleStartTimeUtc: string;
  scheduleEndTimeUtc: string;
  llm: {
    url: string;
    token: string;
    model: string;
    timeoutSeconds: number;
  };
  prompts: NewsLlmPromptTemplate[];
  activePromptId: string | null;
  marketData: Record<string, unknown> | null;
  positionData: Record<string, unknown> | null;
  strategyBindings: NewsLlmStrategyBinding[];
}

export interface NewsLlmConfigResponse {
  config: NewsLlmConfig;
  updatedAt?: string | null;
}

export interface NewsLlmRuntimeSnapshot {
  symbol?: string | null;
  marketData: Record<string, unknown> | null;
  positionData: Record<string, unknown> | null;
  updatedAt?: string | null;
}

export interface NewsLlmTestResult {
  ok: boolean;
  message: string;
  responseSnippet?: string | null;
  renderedPrompt?: string | null;
  payloadContext?: Record<string, unknown>;
  attachments?: Record<string, string>;
  llmResponse?: unknown;
  llmLogId?: string | null;
}

export interface NewsLlmLogEntry {
  id: string;
  status: string;
  createdAt: string;
  model?: string | null;
  durationMs?: number | null;
  promptId?: string | null;
  symbol?: string | null;
  requestId?: string | null;
  request?: string | null;
  response?: string | null;
  error?: string | null;
}

export interface NewsLlmLogsResponse {
  items: NewsLlmLogEntry[];
  total: number;
}

export interface NewsLlmSignalEntry {
  id: string;
  symbol: string;
  rating: number;
  confidence: number;
  status: string;
  createdAt: string;
  strategy?: string | null;
  orderId?: string | null;
  executionStatus?: string | null;
  executionMessage?: string | null;
}

export interface NewsLlmSignalsResponse {
  items: NewsLlmSignalEntry[];
  total: number;
}

export interface NewsLlmRunSignal {
  signalId: string;
  symbol: string;
  action: string;
  confidence?: number | null;
  qty?: number | null;
  sl?: number | null;
  tp?: number | null;
  strategy?: string | null;
  executionStatus?: string | null;
  executionOrderId?: number | null;
  executionReason?: string | null;
}

export interface NewsLlmRunEntry {
  runId: string;
  parentRunId?: string | null;
  trigger: string;
  status: string;
  symbol?: string | null;
  promptId?: string | null;
  llmLogId?: string | null;
  signalIds: string[];
  message?: string | null;
  invalidCount?: number;
  requestPayload?: Record<string, unknown>;
  responsePayload?: unknown;
  signals: NewsLlmRunSignal[];
  createdAt?: string | null;
  updatedAt?: string | null;
}

export interface NewsLlmRunsResponse {
  items: NewsLlmRunEntry[];
  total: number;
  subscribedSymbols: string[];
  nextRuns: Record<string, string>;
}

interface NewsBusinessConfigPayload {
  subscriptions?: Array<Record<string, unknown>>;
  sources?: Array<Record<string, unknown>>;
  scheduleStartTimeUtc?: string | null;
  scheduleEndTimeUtc?: string | null;
  activePromptId?: string | null;
  marketData?: Record<string, unknown> | null;
  positionData?: Record<string, unknown> | null;
  strategyBindings?: Array<Record<string, unknown>>;
}

export interface StrategyTemplateSummary {
  identifier: string;
  name: string;
  description?: string | null;
}

export interface StrategySummary {
  id: string;
  name: string;
  description?: string | null;
  strategyType?: string | null;
  templateId?: string | null;
  active: boolean;
  enabled: boolean;
}

export interface CreateNewsTradeStrategyPayload {
  symbol: string;
  strategyName?: string | null;
  defaultQuantity: number;
  autoStart?: boolean;
}

const DEFAULT_NEWS_TRADE_TEMPLATE: NewsLlmPromptTemplate = {
  id: 'news-llm-trade-default',
  group: 'trade',
  name: 'News LLM Trade Default',
  template:
    '你是新闻交易分析引擎。请基于附件生成交易信号：news.csv（title,published_at,symbol,content）、market_data.csv（timestamp,open,high,low,close,volume，最近开市4小时的5m数据）、positions.csv（symbol,local_symbol,position,avg_cost）。输出 JSON：{"signals":[{"symbol":"{{symbol}}","action":"buy|sell|hold","confidence":0~1,"qty":正数或null,"sl":价格或null,"tp":价格或null,"strategy":"reason"}]}。如果 action=buy 或 sell，必须给出 qty/sl/tp；如果 action=hold，则 qty/sl/tp 必须为 null。',
  updatedAt: null
};

const NEWS_LLM_BASE = 'news-llm';
const NEWS_LLM_LOGS_BASE = 'llm';

export const fetchNewsLlmConfig = async (): Promise<NewsLlmConfigResponse> => {
  const [newsConfigResponse, llmConfigResponse, llmTemplatesResponse] = await Promise.all([
    newsClient.get<{ config?: NewsBusinessConfigPayload; updatedAt?: string | null }>('news/config'),
    strategyClient.get<{ config?: NewsLlmConfig['llm'] }>('llm/config'),
    strategyClient.get<{ templates?: Array<Record<string, unknown>> }>('llm/templates')
  ]);
  const templates = Array.isArray(llmTemplatesResponse.templates)
    ? llmTemplatesResponse.templates
        .filter((entry) => String(entry.module ?? '').trim().toLowerCase() === 'news')
        .filter((entry) => String(entry.group ?? 'default').trim().toLowerCase() === 'trade')
        .map((entry) => ({
          id: String(entry.id ?? ''),
          group: String(entry.group ?? 'trade'),
          name: String(entry.name ?? ''),
          template: String(entry.template ?? ''),
          updatedAt: typeof entry.updated_at === 'string'
            ? entry.updated_at
            : typeof entry.updatedAt === 'string'
              ? entry.updatedAt
              : null
        }))
        .filter((entry) => entry.id && entry.name && entry.template)
    : [];
  const normalizedTemplates = templates.length > 0 ? templates : [DEFAULT_NEWS_TRADE_TEMPLATE];
  const llmConfigPayload = llmConfigResponse.config as Record<string, unknown> | undefined;
  return {
    config: {
      symbols: Array.isArray(newsConfigResponse.config?.subscriptions)
        ? newsConfigResponse.config?.subscriptions.map((entry) => ({
            symbol: String((entry as Record<string, unknown>).symbol ?? ''),
            aliases: Array.isArray((entry as Record<string, unknown>).aliases)
              ? ((entry as Record<string, unknown>).aliases as unknown[])
                  .map((item) => String(item).trim().toUpperCase())
                  .filter((item) => item.length > 0)
              : [],
            intervalSeconds: Number((entry as Record<string, unknown>).intervalMinutes ?? 30) * 60,
            enabled: Boolean((entry as Record<string, unknown>).enabled ?? true)
          }))
        : [],
      sources: Array.isArray(newsConfigResponse.config?.sources)
        ? newsConfigResponse.config.sources.map((entry) => ({
            sourceId: String((entry as Record<string, unknown>).sourceId ?? (entry as Record<string, unknown>).source_id ?? ''),
            name: String((entry as Record<string, unknown>).name ?? ''),
            type: String((entry as Record<string, unknown>).type ?? ''),
            enabled: Boolean((entry as Record<string, unknown>).enabled ?? true),
            limitPerSymbol: Number((entry as Record<string, unknown>).limitPerSymbol ?? 20),
            providers: Array.isArray((entry as Record<string, unknown>).providers)
              ? ((entry as Record<string, unknown>).providers as unknown[]).map((item) => String(item))
              : [],
            urlTemplate: typeof (entry as Record<string, unknown>).urlTemplate === 'string'
              ? String((entry as Record<string, unknown>).urlTemplate)
              : typeof (entry as Record<string, unknown>).url_template === 'string'
                ? String((entry as Record<string, unknown>).url_template)
                : null
          })).filter((entry) => entry.sourceId && entry.name && entry.type)
        : [],
      scheduleStartTimeUtc:
        typeof newsConfigResponse.config?.scheduleStartTimeUtc === 'string'
          ? newsConfigResponse.config.scheduleStartTimeUtc
          : '13:00',
      scheduleEndTimeUtc:
        typeof newsConfigResponse.config?.scheduleEndTimeUtc === 'string'
          ? newsConfigResponse.config.scheduleEndTimeUtc
          : '23:00',
      llm: {
        url: typeof llmConfigPayload?.url === 'string' ? llmConfigPayload.url : '',
        token: typeof llmConfigPayload?.token === 'string' ? llmConfigPayload.token : '',
        model: typeof llmConfigPayload?.model === 'string' ? llmConfigPayload.model : '',
        timeoutSeconds:
          typeof llmConfigPayload?.timeout_seconds === 'number'
            ? llmConfigPayload.timeout_seconds
            : typeof llmConfigPayload?.timeoutSeconds === 'number'
              ? llmConfigPayload.timeoutSeconds
              : 30
      },
      prompts: normalizedTemplates,
      activePromptId: typeof newsConfigResponse.config?.activePromptId === 'string'
        ? newsConfigResponse.config.activePromptId
        : normalizedTemplates[0]?.id ?? null,
      marketData:
        newsConfigResponse.config?.marketData && typeof newsConfigResponse.config.marketData === 'object'
          ? (newsConfigResponse.config.marketData as Record<string, unknown>)
          : null,
      positionData:
        newsConfigResponse.config?.positionData && typeof newsConfigResponse.config.positionData === 'object'
          ? (newsConfigResponse.config.positionData as Record<string, unknown>)
          : null,
      strategyBindings: Array.isArray((newsConfigResponse.config as Record<string, unknown> | undefined)?.strategyBindings)
        ? ((newsConfigResponse.config as Record<string, unknown>).strategyBindings as unknown[])
            .map((entry) => {
              const record = entry as Record<string, unknown>;
              return {
                symbol: String(record.symbol ?? '').trim().toUpperCase(),
                strategyId:
                  typeof record.strategyId === 'string'
                    ? record.strategyId
                    : typeof record.strategy_id === 'string'
                      ? record.strategy_id
                      : null,
                strategyName:
                  typeof record.strategyName === 'string'
                    ? record.strategyName
                    : typeof record.strategy_name === 'string'
                      ? record.strategy_name
                      : null,
                templateId:
                  typeof record.templateId === 'string'
                    ? record.templateId
                    : typeof record.template_id === 'string'
                      ? record.template_id
                      : null,
                defaultQuantity: Math.max(
                  1,
                  Number(record.defaultQuantity ?? record.default_quantity ?? 1) || 1
                ),
                enabled: Boolean(record.enabled ?? true),
                autoStart: Boolean(record.autoStart ?? record.auto_start ?? true),
                lastBoundAt:
                  typeof record.lastBoundAt === 'string'
                    ? record.lastBoundAt
                    : typeof record.last_bound_at === 'string'
                      ? record.last_bound_at
                      : null
              } satisfies NewsLlmStrategyBinding;
            })
            .filter((entry) => entry.symbol.length > 0)
        : []
    },
    updatedAt: newsConfigResponse.updatedAt ?? null
  };
};

export const saveNewsLlmConfig = async (config: NewsLlmConfig): Promise<NewsLlmConfigResponse> => {
  await Promise.all([
    newsClient.put('news/config', {
      config: {
        subscriptions: config.symbols.map((entry) => ({
          symbol: entry.symbol.trim().toUpperCase(),
          aliases: entry.aliases
            .map((item) => item.trim().toUpperCase())
            .filter((item) => item.length > 0 && item !== entry.symbol.trim().toUpperCase()),
          intervalMinutes: Math.max(1, Math.round((entry.intervalSeconds || 1800) / 60)),
          enabled: entry.enabled
        })),
        sources: config.sources.map((entry) => ({
          sourceId: entry.sourceId,
          name: entry.name,
          type: entry.type,
          enabled: entry.enabled,
          limitPerSymbol: Math.max(1, Math.round(entry.limitPerSymbol || 20)),
          providers: entry.providers,
          urlTemplate: entry.urlTemplate ?? null
        })),
        scheduleStartTimeUtc: config.scheduleStartTimeUtc,
        scheduleEndTimeUtc: config.scheduleEndTimeUtc,
        activePromptId: config.activePromptId,
        marketData: config.marketData,
        positionData: config.positionData,
        strategyBindings: config.strategyBindings
          .map((entry) => ({
            symbol: entry.symbol.trim().toUpperCase(),
            strategyId: entry.strategyId?.trim() || null,
            strategyName: entry.strategyName?.trim() || null,
            templateId: entry.templateId?.trim() || null,
            defaultQuantity: Math.max(1, Math.round(entry.defaultQuantity || 1)),
            enabled: entry.enabled,
            autoStart: entry.autoStart,
            lastBoundAt: entry.lastBoundAt ?? null
          }))
          .filter((entry) => entry.symbol.length > 0)
      }
    }),
    strategyClient.put('llm/config', {
      config: {
        url: config.llm.url,
        token: config.llm.token,
        model: config.llm.model,
        timeout_seconds: config.llm.timeoutSeconds,
        is_new_session: true
      }
    }),
    strategyClient.put('llm/templates', {
      templates: config.prompts.map((entry) => ({
        id: entry.id,
        module: 'news',
        group: 'trade',
        name: entry.name,
        template: entry.template,
        enabled: true,
        updated_at: entry.updatedAt ?? null
      }))
    })
  ]);
  return fetchNewsLlmConfig();
};

export const testNewsLlmPrompt = async (payload: {
  promptId: string | null;
  symbol?: string;
  maxNewsItems?: number;
  runLlm?: boolean;
  marketData?: Record<string, unknown> | null;
  positionData?: Record<string, unknown> | null;
}): Promise<NewsLlmTestResult> => {
  return newsClient.post<NewsLlmTestResult>(`${NEWS_LLM_BASE}/prompts/test`, payload);
};

export const fetchNewsLlmRuntimeSnapshot = async (symbol?: string): Promise<NewsLlmRuntimeSnapshot> => {
  const normalized = typeof symbol === 'string' ? symbol.trim().toUpperCase() : undefined;
  return newsClient.get<NewsLlmRuntimeSnapshot>(`${NEWS_LLM_BASE}/runtime-snapshot`, {
    query: {
      symbol: normalized
    }
  });
};

export const fetchNewsLlmLogs = async (params: {
  status?: string | null;
  start?: string | null;
  end?: string | null;
  page?: number;
  pageSize?: number;
}): Promise<NewsLlmLogsResponse> => {
  return newsClient.get<NewsLlmLogsResponse>(`${NEWS_LLM_LOGS_BASE}/logs`, {
    query: {
      status: params.status ?? undefined,
      start: params.start ?? undefined,
      end: params.end ?? undefined,
      page: params.page ?? undefined,
      page_size: params.pageSize ?? undefined
    }
  });
};

export const fetchNewsLlmSignals = async (params: {
  status?: string | null;
  executionStatus?: string | null;
  symbol?: string | null;
  page?: number;
  pageSize?: number;
}): Promise<NewsLlmSignalsResponse> => {
  return newsClient.get<NewsLlmSignalsResponse>(`${NEWS_LLM_BASE}/signals`, {
    query: {
      status: params.status ?? undefined,
      execution_status: params.executionStatus ?? undefined,
      symbol: params.symbol ?? undefined,
      page: params.page ?? undefined,
      page_size: params.pageSize ?? undefined
    }
  });
};

export const fetchNewsLlmRuns = async (limit = 30): Promise<NewsLlmRunsResponse> => {
  return newsClient.get<NewsLlmRunsResponse>(`${NEWS_LLM_BASE}/runs`, {
    query: { limit }
  });
};

export const retryNewsLlmRun = async (runId: string): Promise<NewsLlmRunEntry> => {
  return newsClient.post<NewsLlmRunEntry>(`${NEWS_LLM_BASE}/runs/${encodeURIComponent(runId)}/retry-llm`, {});
};

export const regenerateNewsLlmRunSignals = async (runId: string): Promise<NewsLlmRunEntry> => {
  return newsClient.post<NewsLlmRunEntry>(`${NEWS_LLM_BASE}/runs/${encodeURIComponent(runId)}/regenerate-signals`, {});
};

export const resendNewsLlmRunToStrategy = async (runId: string): Promise<NewsLlmRunEntry> => {
  return newsClient.post<NewsLlmRunEntry>(`${NEWS_LLM_BASE}/runs/${encodeURIComponent(runId)}/resend-strategy`, {});
};

export const fetchStrategyTemplates = async (): Promise<StrategyTemplateSummary[]> => {
  const response = await strategyClient.get<{ templates?: Array<Record<string, unknown>> }>('templates');
  if (!Array.isArray(response.templates)) {
    return [];
  }
  return response.templates
    .map((entry) => ({
      identifier: String(entry.identifier ?? '').trim(),
      name: String(entry.name ?? '').trim(),
      description: typeof entry.description === 'string' ? entry.description : null
    }))
    .filter((entry) => entry.identifier.length > 0);
};

export const fetchStrategies = async (): Promise<StrategySummary[]> => {
  const response = await strategyClient.get<{ strategies?: Array<Record<string, unknown>> }>('');
  if (!Array.isArray(response.strategies)) {
    return [];
  }
  return response.strategies
    .map((entry) => ({
      id: String(entry.strategy_id ?? entry.strategyId ?? entry.id ?? '').trim(),
      name: String(entry.name ?? entry.title ?? '').trim(),
      description: typeof entry.description === 'string' ? entry.description : null,
      strategyType:
        typeof entry.strategy_type === 'string'
          ? entry.strategy_type
          : typeof entry.strategyType === 'string'
            ? entry.strategyType
            : null,
      templateId:
        typeof entry.template_id === 'string'
          ? entry.template_id
          : typeof entry.templateId === 'string'
            ? entry.templateId
            : null,
      active: Boolean((entry.status as { active?: unknown } | undefined)?.active ?? entry.active ?? false),
      enabled: Boolean(entry.enabled ?? (entry.status as { enabled?: unknown } | undefined)?.enabled ?? true)
    }))
    .filter((entry) => entry.id.length > 0 && entry.name.length > 0);
};

const slugifyStrategyToken = (value: string): string =>
  value
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, 48) || 'symbol';

export const createNewsTradeStrategy = async (
  payload: CreateNewsTradeStrategyPayload
): Promise<StrategySummary> => {
  const symbol = payload.symbol.trim().toUpperCase();
  const strategyId = `news-llm-trade-${slugifyStrategyToken(symbol)}-${Date.now().toString(36)}`;
  const strategyName = payload.strategyName?.trim() || `News LLM ${symbol}`;
  const response = await strategyClient.post<Record<string, unknown>>('', {
    strategy_id: strategyId,
    strategy_type: 'news_llm_trade',
    title: strategyName,
    description: `News LLM auto-bound strategy for ${symbol}`,
    data_source: 'news-signal:push',
    symbol,
    instrument: symbol,
    enabled: true,
    auto_start: payload.autoStart ?? true,
    schedule: {
      skip_weekends: true,
      windows: [{ start: '07:00:00', end: '16:00:00' }],
      timezone: 'America/New_York'
    },
    parameters: {
      symbol,
      symbol_whitelist: [symbol],
      default_quantity: Math.max(1, Math.round(payload.defaultQuantity || 1)),
      allowed_actions: ['BUY', 'SELL', 'CLOSE']
    }
  });
  const resolvedId = String(response.id ?? strategyId);
  await strategyClient.post<Record<string, unknown>>(`${encodeURIComponent(resolvedId)}/schedule`, {
    skip_weekends: true,
    windows: [{ start: '07:00:00', end: '16:00:00' }],
    timezone: 'America/New_York'
  });
  return {
    id: resolvedId,
    name: String(response.name ?? response.title ?? strategyName),
    description: typeof response.description === 'string' ? response.description : null,
    strategyType:
      typeof response.strategy_type === 'string'
        ? response.strategy_type
        : typeof response.strategyType === 'string'
          ? response.strategyType
          : 'news_llm_trade',
    templateId:
      typeof response.template_id === 'string'
        ? response.template_id
        : typeof response.templateId === 'string'
          ? response.templateId
          : 'news_llm_trade',
    active: Boolean((response.status as { active?: unknown } | undefined)?.active ?? response.active ?? false),
    enabled: Boolean(response.enabled ?? (response.status as { enabled?: unknown } | undefined)?.enabled ?? true)
  };
};
