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
