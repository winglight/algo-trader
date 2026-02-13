import { newsClient } from './api/client';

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

export const fetchNews = async (filters: NewsQueryFilters): Promise<NewsQueryResult> => {
  return newsClient.get<NewsQueryResult>('news', {
    query: {
      symbol: filters.symbol || undefined,
      limit: filters.limit ?? undefined
    }
  });
};
