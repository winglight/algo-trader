import type { SymbolInfo, TimeframeOption } from '@features/dashboard/types';
import { resolveApiUrl } from './config.js';

export interface MarketCatalogEntryPayload {
  symbol?: string;
  data_type?: string;
  start?: string | null;
  end?: string | null;
  path?: string;
  size_bytes?: number;
  updated_at?: string;
}

export interface MarketCatalogListResponse {
  items?: MarketCatalogEntryPayload[] | null;
  total?: number | null;
  last_refreshed?: string | null;
}

export interface MarketDirectoryResult {
  symbols: SymbolInfo[];
  timeframes: TimeframeOption[];
  lastRefreshed?: string | null;
}

export class MarketDirectoryError extends Error {
  constructor(message: string, public readonly status?: number) {
    super(message);
    this.name = 'MarketDirectoryError';
  }
}

const absoluteUrl = (path: string): string => {
  const resolved = resolveApiUrl(path);
  if (resolved.startsWith('http://') || resolved.startsWith('https://')) {
    return resolved;
  }
  if (typeof window !== 'undefined' && window.location) {
    const prefix = resolved.startsWith('/') ? '' : '/';
    return `${window.location.origin}${prefix}${resolved}`;
  }
  return resolved;
};

const requestJson = async <T>(path: string, token: string): Promise<T> => {
  const url = absoluteUrl(path);
  const response = await fetch(url, {
    method: 'GET',
    headers: {
      Accept: 'application/json',
      Authorization: `Bearer ${token}`
    }
  });

  if (response.status === 401) {
    throw new MarketDirectoryError('认证状态已失效，请重新登录', response.status);
  }
  if (!response.ok) {
    throw new MarketDirectoryError('获取行情目录失败', response.status);
  }

  try {
    return (await response.json()) as T;
  } catch (error) {
    throw new MarketDirectoryError('解析行情目录响应失败', response.status);
  }
};

const timeframeLabels: Record<string, string> = {
  '1s': '1秒',
  '5s': '5秒',
  '10s': '10秒',
  '15s': '15秒',
  '30s': '30秒',
  '1m': '1分',
  '3m': '3分',
  '5m': '5分',
  '15m': '15分',
  '30m': '30分',
  '1h': '1小时',
  '4h': '4小时',
  '1d': '日线',
  '1w': '周线'
};

const toSymbolInfo = (symbol: string): SymbolInfo => ({
  symbol,
  description: symbol,
  exchange: '—'
});

const toTimeframeOption = (value: string): TimeframeOption => ({
  value,
  label: timeframeLabels[value] ?? value
});

export const fetchMarketDirectory = async (token: string): Promise<MarketDirectoryResult> => {
  const payload = await requestJson<MarketCatalogListResponse>('/data/market/ranges', token);
  const entries = Array.isArray(payload.items) ? payload.items : [];

  const symbolSet = new Set<string>();
  const timeframeSet = new Set<string>();
  for (const entry of entries) {
    if (entry.symbol) {
      symbolSet.add(entry.symbol);
    }
    if (entry.data_type) {
      timeframeSet.add(entry.data_type);
    }
  }

  const symbols = Array.from(symbolSet)
    .sort((a, b) => a.localeCompare(b))
    .map(toSymbolInfo);
  const timeframes = Array.from(timeframeSet)
    .sort((a, b) => a.localeCompare(b))
    .map(toTimeframeOption);

  return {
    symbols,
    timeframes,
    lastRefreshed: payload.last_refreshed ?? null
  };
};
