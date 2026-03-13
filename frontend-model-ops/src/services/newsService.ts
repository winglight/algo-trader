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

export interface NewsSourceTestPayload {
  source_id: string;
  params?: Record<string, unknown>;
  limit?: number;
  ingest?: boolean;
  sample_size?: number;
}

const normalizeSymbols = (symbols: string[] | undefined): string[] => {
  if (!Array.isArray(symbols)) {
    return [];
  }
  return symbols
    .map((item) => item.trim().toUpperCase())
    .filter((item) => item.length > 0);
};

export const fetchNews = async (filters: NewsQueryFilters): Promise<NewsQueryResult> => {
  return newsClient.get<NewsQueryResult>('news', {
    query: {
      symbol: filters.symbol || undefined,
      limit: filters.limit ?? undefined
    }
  });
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
