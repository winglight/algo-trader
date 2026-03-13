import { newsClient } from './api/client';
import type {
  NewsSourceConfig,
  NewsSourceTestResponse,
  NewsSourcesResponse
} from '../app/routes/news/types';

export interface NewsArticle {
  id: string;
  source: string;
  title: string;
  summary: string;
  symbols: string[];
  sentiment: number;
  sentimentTag?: string | null;
  sentimentReason?: string | null;
  publishedAt: string;
}

export interface NewsQueryFilters {
  symbol?: string;
  limit?: number;
}

export interface NewsQueryResult {
  items: NewsArticle[];
  total: number;
}

export interface NewsSentimentScoreResult {
  total: number;
  scored: number;
  skipped: number;
}

export interface NewsJobStatus {
  jobId: string;
  jobType: string;
  status: string;
  symbol?: string;
  limit: number;
  progress: number;
  processed: number;
  total: number;
  message?: string | null;
  result: Record<string, unknown>;
  createdAt: string;
  updatedAt: string;
}

export interface NewsSourceTestPayload {
  source_id: string;
  params?: Record<string, unknown>;
  limit?: number;
  ingest?: boolean;
  sample_size?: number;
}

export interface NewsJobStartPayload {
  symbol?: string;
  limit?: number;
}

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

const toStringArray = (value: unknown): string[] => {
  if (!Array.isArray(value)) {
    return [];
  }
  return value.filter((entry): entry is string => typeof entry === 'string' && entry.length > 0);
};

const mapNewsArticle = (payload: Record<string, unknown>): NewsArticle | null => {
  const rawId = payload.id;
  const id = typeof rawId === 'string' ? rawId : typeof rawId === 'number' ? String(rawId) : null;
  const title = typeof payload.title === 'string' ? payload.title : null;
  const summary = typeof payload.summary === 'string' ? payload.summary : '';
  const source = typeof payload.source === 'string' ? payload.source : '未知来源';
  const sentiment = toNumber(payload.sentiment) ?? 0;
  const publishedAtRaw = typeof payload.published_at === 'string'
    ? payload.published_at
    : typeof payload.publishedAt === 'string'
      ? payload.publishedAt
      : null;
  if (!id || !title || !publishedAtRaw) {
    return null;
  }
  return {
    id,
    source,
    title,
    summary,
    symbols: toStringArray(payload.symbols),
    sentiment,
    sentimentTag: typeof payload.sentiment_tag === 'string'
      ? payload.sentiment_tag
      : typeof payload.sentimentTag === 'string'
        ? payload.sentimentTag
        : null,
    sentimentReason: typeof payload.sentiment_reason === 'string'
      ? payload.sentiment_reason
      : typeof payload.sentimentReason === 'string'
        ? payload.sentimentReason
        : null,
    publishedAt: publishedAtRaw
  };
};

const normalizeSymbols = (symbols: string[] | undefined): string[] => {
  if (!Array.isArray(symbols)) {
    return [];
  }
  return symbols
    .map((item) => item.trim().toUpperCase())
    .filter((item) => item.length > 0);
};

const mapNewsJob = (payload: Record<string, unknown>): NewsJobStatus | null => {
  const jobId = typeof payload.job_id === 'string' ? payload.job_id : null;
  const jobType = typeof payload.job_type === 'string' ? payload.job_type : null;
  if (!jobId || !jobType) {
    return null;
  }
  return {
    jobId,
    jobType,
    status: typeof payload.status === 'string' ? payload.status : 'running',
    symbol: typeof payload.symbol === 'string' ? payload.symbol : undefined,
    limit: typeof payload.limit === 'number' ? payload.limit : 20,
    progress: typeof payload.progress === 'number' ? payload.progress : 0,
    processed: typeof payload.processed === 'number' ? payload.processed : 0,
    total: typeof payload.total === 'number' ? payload.total : 0,
    message: typeof payload.message === 'string' ? payload.message : null,
    result:
      payload.result && typeof payload.result === 'object'
        ? ({ ...(payload.result as Record<string, unknown>) } as Record<string, unknown>)
        : {},
    createdAt: typeof payload.created_at === 'string' ? payload.created_at : new Date().toISOString(),
    updatedAt: typeof payload.updated_at === 'string' ? payload.updated_at : new Date().toISOString()
  };
};

export const fetchNews = async (filters: NewsQueryFilters): Promise<NewsQueryResult> => {
  const response = await newsClient.get<{ items?: unknown; total?: unknown }>('news', {
    query: {
      symbol: filters.symbol || undefined,
      limit: filters.limit ?? undefined
    }
  });
  const rawItems = Array.isArray(response.items) ? response.items : [];
  const items: NewsArticle[] = [];
  for (const entry of rawItems) {
    if (entry && typeof entry === 'object') {
      const mapped = mapNewsArticle(entry as Record<string, unknown>);
      if (mapped) {
        items.push(mapped);
      }
    }
  }
  const total = typeof response.total === 'number' ? response.total : items.length;
  return { items, total };
};

export const fetchNewsSources = async (): Promise<NewsSourcesResponse> => {
  return newsClient.get<NewsSourcesResponse>('news/sources');
};

export const updateNewsSources = async (
  sources: NewsSourceConfig[]
): Promise<NewsSourcesResponse> => {
  return newsClient.put<NewsSourcesResponse>('news/sources', { sources });
};

export const testNewsSource = async (
  payload: NewsSourceTestPayload
): Promise<NewsSourceTestResponse> => {
  return newsClient.post<NewsSourceTestResponse>('news/sources/test', payload);
};

export const triggerNewsSourceRefresh = async (options: {
  symbols?: string[];
  limit?: number;
} = {}): Promise<void> => {
  const response = await fetchNewsSources();
  const sourceIds = (response.sources ?? [])
    .filter((source) => source.enabled !== false)
    .map((source) => source.source_id)
    .filter((sourceId) => typeof sourceId === 'string' && sourceId.trim().length > 0);
  if (sourceIds.length === 0) {
    throw new Error('未配置可用新闻源，请先在 Sources 面板启用来源');
  }
  const symbols = normalizeSymbols(options.symbols);
  const limit = Math.max(1, Math.min(200, options.limit ?? 20));
  for (const sourceId of sourceIds) {
    const payload: NewsSourceTestPayload = {
      source_id: sourceId,
      ingest: true,
      limit,
      sample_size: 1
    };
    if (symbols.length > 0) {
      payload.params = { symbols };
    }
    await testNewsSource(payload);
  }
};

export const scoreNewsSentiment = async (options: {
  symbol?: string;
  limit?: number;
} = {}): Promise<NewsSentimentScoreResult> => {
  const payload: Record<string, unknown> = {
    limit:
      typeof options.limit === 'number' && Number.isFinite(options.limit)
        ? Math.max(1, Math.min(200, options.limit))
        : 20
  };
  const symbol = typeof options.symbol === 'string' ? options.symbol.trim().toUpperCase() : '';
  if (symbol) {
    payload.symbol = symbol;
  }
  return newsClient.post<NewsSentimentScoreResult>('news/sentiment/score', payload);
};

export const startNewsRefreshJob = async (options: NewsJobStartPayload = {}): Promise<NewsJobStatus> => {
  const payload: Record<string, unknown> = {
    limit:
      typeof options.limit === 'number' && Number.isFinite(options.limit)
        ? Math.max(1, Math.min(200, options.limit))
        : 20
  };
  const symbol = typeof options.symbol === 'string' ? options.symbol.trim().toUpperCase() : '';
  if (symbol) {
    payload.symbol = symbol;
  }
  const response = await newsClient.post<Record<string, unknown>>('news/jobs/refresh', payload);
  const mapped = mapNewsJob(response);
  if (!mapped) {
    throw new Error('刷新任务创建失败');
  }
  return mapped;
};

export const startNewsSentimentJob = async (options: NewsJobStartPayload = {}): Promise<NewsJobStatus> => {
  const payload: Record<string, unknown> = {
    limit:
      typeof options.limit === 'number' && Number.isFinite(options.limit)
        ? Math.max(1, Math.min(200, options.limit))
        : 20
  };
  const symbol = typeof options.symbol === 'string' ? options.symbol.trim().toUpperCase() : '';
  if (symbol) {
    payload.symbol = symbol;
  }
  const response = await newsClient.post<Record<string, unknown>>('news/jobs/sentiment', payload);
  const mapped = mapNewsJob(response);
  if (!mapped) {
    throw new Error('AI 评估任务创建失败');
  }
  return mapped;
};

export const getNewsJob = async (jobId: string): Promise<NewsJobStatus> => {
  const response = await newsClient.get<Record<string, unknown>>(`news/jobs/${jobId}`);
  const mapped = mapNewsJob(response);
  if (!mapped) {
    throw new Error('任务状态读取失败');
  }
  return mapped;
};

export const listRecentNewsJobs = async (limit = 20): Promise<NewsJobStatus[]> => {
  const response = await newsClient.get<{ items?: unknown }>('news/jobs', {
    query: {
      limit: Math.max(1, Math.min(50, limit))
    }
  });
  const rawItems = Array.isArray(response.items) ? response.items : [];
  const jobs: NewsJobStatus[] = [];
  for (const item of rawItems) {
    if (item && typeof item === 'object') {
      const mapped = mapNewsJob(item as Record<string, unknown>);
      if (mapped) {
        jobs.push(mapped);
      }
    }
  }
  return jobs;
};
