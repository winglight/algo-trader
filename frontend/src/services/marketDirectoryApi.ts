import type { SymbolInfo, TimeframeOption } from '@features/dashboard/types';
import { resolveTickSize } from '@features/dashboard/utils/priceFormatting';
import { resolveRequestUrl } from './config.js';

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
  preferred_symbol?: string | null;
}

export interface MarketDirectoryResult {
  symbols: SymbolInfo[];
  timeframes: TimeframeOption[];
  lastRefreshed?: string | null;
  preferredSymbol?: string | null;
}

export class MarketDirectoryError extends Error {
  constructor(message: string, public readonly status?: number) {
    super(message);
    this.name = 'MarketDirectoryError';
  }
}

const requestJson = async <T>(path: string, token: string): Promise<T> => {
  const response = await fetch(resolveRequestUrl(path), {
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

const normaliseTimeframeValue = (value: string | null | undefined): string | null => {
  if (!value) {
    return null;
  }
  const trimmed = value.trim();
  if (!trimmed) {
    return null;
  }
  const match = /^(?:bar_)?(\d+)([smhdw])s?$/i.exec(trimmed);
  if (!match) {
    return null;
  }
  const [, magnitude, unit] = match;
  return `${magnitude}${unit.toLowerCase()}`;
};

const timeframeLikePattern = /^(?:bar_)?\d+[smhdw]s?$/i;

const hasAlphabeticCharacter = (value: string): boolean => /[A-Za-z]/.test(value);

const normaliseSymbolValue = (value: string | null | undefined): string | null => {
  if (!value) {
    return null;
  }
  const trimmed = value.trim();
  if (!trimmed) {
    return null;
  }
  const withoutPrefix = trimmed.replace(/^symbol[:=]/i, '');
  if (
    timeframeLikePattern.test(withoutPrefix) ||
    withoutPrefix.toLowerCase() === 'bars' ||
    withoutPrefix.includes('=') ||
    !hasAlphabeticCharacter(withoutPrefix)
  ) {
    return null;
  }
  return withoutPrefix;
};

const splitPathSegments = (value: string): string[] =>
  value
    .replace(/\\+/g, '/')
    .split('/')
    .map((segment) => segment.trim())
    .filter((segment) => Boolean(segment));

const extractSymbolFromPath = (path: string | null | undefined): string | null => {
  if (!path) {
    return null;
  }
  const segments = splitPathSegments(path);
  for (let i = segments.length - 1; i >= 0; i -= 1) {
    const segment = segments[i];
    if (!segment || segment.includes('.')) {
      continue;
    }
    const match = /symbol[:=]([^/]+)/i.exec(segment);
    if (match && match[1]) {
      const candidate = normaliseSymbolValue(match[1]);
      if (candidate) {
        return candidate;
      }
      continue;
    }
    if (segment.toLowerCase() === 'symbol' && i + 1 < segments.length) {
      const candidate = normaliseSymbolValue(segments[i + 1]);
      if (candidate) {
        return candidate;
      }
      continue;
    }
    const candidate = normaliseSymbolValue(segment);
    if (candidate) {
      return candidate;
    }
  }
  return null;
};

const extractTimeframeFromPath = (path: string | null | undefined): string | null => {
  if (!path) {
    return null;
  }
  const segments = splitPathSegments(path);
  for (const segment of segments) {
    if (timeframeLikePattern.test(segment)) {
      const normalised = normaliseTimeframeValue(segment);
      if (normalised) {
        return normalised;
      }
    }
  }
  return null;
};

const toSymbolInfo = (symbol: string): SymbolInfo => ({
  symbol,
  description: symbol,
  exchange: '—',
  tickSize: resolveTickSize(symbol)
});

const toTimeframeOption = (value: string): TimeframeOption => ({
  value,
  label: timeframeLabels[value] ?? value
});

export const fetchMarketDirectory = async (token: string): Promise<MarketDirectoryResult> => {
  const payload = await requestJson<MarketCatalogListResponse>('/data/market/ranges', token);
  const entries = Array.isArray(payload.items) ? payload.items : [];
  const preferredSymbol = normaliseSymbolValue(payload.preferred_symbol) ?? null;

  const symbolSet = new Set<string>();
  const timeframeSet = new Set<string>();
  for (const entry of entries) {
    const symbolValue = normaliseSymbolValue(entry.symbol) ?? extractSymbolFromPath(entry.path);
    if (symbolValue) {
      symbolSet.add(symbolValue);
    }
    const timeframeValue =
      normaliseTimeframeValue(entry.data_type) ?? extractTimeframeFromPath(entry.path);
    if (timeframeValue) {
      timeframeSet.add(timeframeValue);
    }
  }

  if (preferredSymbol) {
    symbolSet.add(preferredSymbol);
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
    lastRefreshed: payload.last_refreshed ?? null,
    preferredSymbol
  };
};

export const __TESTING__ = {
  normaliseSymbolValue,
  extractSymbolFromPath
};
