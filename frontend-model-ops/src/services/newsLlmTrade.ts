import { newsClient } from './api/client';

export interface NewsLlmSymbolConfig {
  symbol: string;
  intervalSeconds: number;
  enabled: boolean;
}

export interface NewsLlmPromptTemplate {
  id: string;
  name: string;
  template: string;
  updatedAt?: string | null;
}

export interface NewsLlmConfig {
  symbols: NewsLlmSymbolConfig[];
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
  marketData: Record<string, unknown> | null;
  positionData: Record<string, unknown> | null;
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

const NEWS_LLM_BASE = 'news-llm';
const NEWS_LLM_LOGS_BASE = 'llm';

export const fetchNewsLlmConfig = async (): Promise<NewsLlmConfigResponse> => {
  return newsClient.get<NewsLlmConfigResponse>(`${NEWS_LLM_BASE}/config`);
};

export const saveNewsLlmConfig = async (config: NewsLlmConfig): Promise<NewsLlmConfigResponse> => {
  return newsClient.put<NewsLlmConfigResponse>(`${NEWS_LLM_BASE}/config`, { config });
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
  const normalized = typeof symbol === 'string' ? symbol.trim().toUpperCase() : '';
  let marketData: Record<string, unknown> | null = null;
  let positionData: Record<string, unknown> | null = null;
  if (normalized) {
    const ticker = await newsClient.get<Record<string, unknown>>('/market/ticker/latest', {
      query: {
        symbol: normalized
      }
    });
    marketData = {
      symbol: normalized,
      timestamp: ticker.timestamp ?? null,
      bid: ticker.bid ?? null,
      ask: ticker.ask ?? null,
      last: ticker.last ?? null,
      close: ticker.close ?? null,
      volume: ticker.volume ?? null,
      raw: ticker
    };
  }
  const positions = await newsClient.get<Record<string, unknown>>('/account/positions', {
    query: {
      refresh: true
    }
  });
  positionData = {
    account: positions.account ?? null,
    currency: positions.currency ?? null,
    updatedAt: positions.updated_at ?? null,
    positions: Array.isArray(positions.positions) ? positions.positions : []
  };
  return { marketData, positionData };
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
