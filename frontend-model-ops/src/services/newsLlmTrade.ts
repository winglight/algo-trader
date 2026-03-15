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
}

const DEFAULT_NEWS_TRADE_TEMPLATE: NewsLlmPromptTemplate = {
  id: 'news-llm-trade-default',
  group: 'trade',
  name: 'News LLM Trade Default',
  template:
    '你是新闻交易分析引擎。请基于附件生成交易信号：news.csv（title,published_at,symbol,content）、market_data.csv（timestamp,open,high,low,close,volume，最近开市4小时的5m数据）、positions.csv（symbol,local_symbol,position,avg_cost）。输出 JSON：{"signals":[{"symbol":"{{symbol}}","action":"buy|sell|hold","confidence":0~1,"strategy":"reason"}]}。',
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
          : null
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
        positionData: config.positionData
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
