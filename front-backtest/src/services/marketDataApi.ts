import { resolveRequestUrl } from './config.js';
import type {
  MarketDataBackfillJob,
  MarketDataBackfillResponse,
  MarketDataRange,
  MarketDataRangeResponse
} from '@features/backtest/types';

export interface MarketDataRangeQuery {
  symbol?: string;
  dataType?: string;
  refresh?: boolean;
}

export interface MarketDataBackfillRequest {
  symbol: string;
  dataType: string;
  start: string;
  end: string;
  metadata?: Record<string, unknown> | null;
}

const resolveHeaders = (token: string, init?: RequestInit): HeadersInit => ({
  Accept: 'application/json',
  Authorization: `Bearer ${token}`,
  'Content-Type': 'application/json',
  ...(init?.headers ?? {})
});

const requestJson = async <T>(path: string, token: string, init?: RequestInit): Promise<T> => {
  const response = await fetch(resolveRequestUrl(path), {
    ...init,
    headers: resolveHeaders(token, init)
  });
  if (!response.ok) {
    throw new Error('MARKET_DATA_API_REQUEST_FAILED');
  }
  const text = await response.text();
  if (!text) {
    throw new Error('MARKET_DATA_API_EMPTY_RESPONSE');
  }
  return JSON.parse(text) as T;
};

export const fetchMarketDataRanges = async (
  token: string,
  params: MarketDataRangeQuery
): Promise<MarketDataRangeResponse> => {
  const search = new URLSearchParams();
  if (params.symbol) {
    search.set('symbol', params.symbol);
  }
  if (params.dataType) {
    search.set('data_type', params.dataType);
  }
  if (params.refresh) {
    search.set('refresh', params.refresh ? 'true' : 'false');
  }
  const query = search.toString();
  const path = query ? `/data/market/ranges?${query}` : '/data/market/ranges';
  const json = await requestJson<Record<string, unknown>>(path, token);
  const items = Array.isArray(json['items']) ? json['items'] : [];
  const mappedItems: MarketDataRange[] = items.map((entry) => mapMarketDataRange(entry));
  return {
    items: mappedItems,
    total: typeof json['total'] === 'number' ? json['total'] : mappedItems.length,
    lastRefreshed: typeof json['last_refreshed'] === 'string' ? json['last_refreshed'] : (json['lastRefreshed'] as string | undefined),
    preferredSymbol: typeof json['preferred_symbol'] === 'string'
      ? (json['preferred_symbol'] as string)
      : (json['preferredSymbol'] as string | undefined)
  };
};

export const requestMarketDataBackfill = async (
  token: string,
  payload: MarketDataBackfillRequest
): Promise<MarketDataBackfillResponse> => {
  const body = {
    symbol: payload.symbol,
    data_type: payload.dataType,
    start: payload.start,
    end: payload.end,
    metadata: payload.metadata ?? undefined
  };
  const json = await requestJson<Record<string, unknown>>(
    '/data/market/backfill',
    token,
    {
      method: 'POST',
      body: JSON.stringify(body)
    }
  );
  const jobPayload = json['job'];
  return {
    job: mapMarketDataBackfillJob(jobPayload),
    executed: Boolean(json['executed'])
  };
};

const mapMarketDataRange = (payload: unknown): MarketDataRange => {
  if (!payload || typeof payload !== 'object') {
    return {
      symbol: 'UNKNOWN',
      dataType: 'unknown',
      start: null,
      end: null,
      path: '',
      sizeBytes: 0,
      updatedAt: new Date().toISOString(),
      recordCount: null
    };
  }
  const record = payload as Record<string, unknown>;
  const symbol = typeof record['symbol'] === 'string' ? (record['symbol'] as string) : 'UNKNOWN';
  const dataTypeCandidate =
    typeof record['data_type'] === 'string'
      ? (record['data_type'] as string)
      : typeof record['dataType'] === 'string'
      ? (record['dataType'] as string)
      : 'unknown';
  const sizeBytes =
    typeof record['size_bytes'] === 'number'
      ? (record['size_bytes'] as number)
      : (record['sizeBytes'] as number | undefined) ?? 0;
  const recordCount =
    typeof record['record_count'] === 'number'
      ? (record['record_count'] as number)
      : (record['recordCount'] as number | undefined) ?? null;
  const updatedAt =
    typeof record['updated_at'] === 'string'
      ? (record['updated_at'] as string)
      : (record['updatedAt'] as string | undefined) ?? new Date().toISOString();
  return {
    symbol,
    dataType: dataTypeCandidate,
    start: (record['start'] as string | undefined) ?? null,
    end: (record['end'] as string | undefined) ?? null,
    path: typeof record['path'] === 'string' ? (record['path'] as string) : '',
    sizeBytes,
    updatedAt,
    recordCount
  };
};

const mapMarketDataBackfillJob = (payload: unknown): MarketDataBackfillJob => {
  if (!payload || typeof payload !== 'object') {
    const now = new Date().toISOString();
    return {
      id: 'unknown-job',
      symbol: 'UNKNOWN',
      dataType: 'unknown',
      start: now,
      end: now,
      status: 'pending',
      attempts: 0,
      createdAt: now,
      updatedAt: now,
      error: null,
      metadata: null,
      logs: []
    };
  }
  const record = payload as Record<string, unknown>;
  const now = new Date().toISOString();
  return {
    id: typeof record['id'] === 'string' ? (record['id'] as string) : 'unknown-job',
    symbol: typeof record['symbol'] === 'string' ? (record['symbol'] as string) : 'UNKNOWN',
    dataType:
      typeof record['data_type'] === 'string'
        ? (record['data_type'] as string)
        : typeof record['dataType'] === 'string'
        ? (record['dataType'] as string)
        : 'unknown',
    start: typeof record['start'] === 'string' ? (record['start'] as string) : now,
    end: typeof record['end'] === 'string' ? (record['end'] as string) : now,
    status: typeof record['status'] === 'string' ? (record['status'] as string) : 'pending',
    attempts: typeof record['attempts'] === 'number' ? (record['attempts'] as number) : 0,
    createdAt:
      typeof record['created_at'] === 'string'
        ? (record['created_at'] as string)
        : (record['createdAt'] as string | undefined) ?? now,
    updatedAt:
      typeof record['updated_at'] === 'string'
        ? (record['updated_at'] as string)
        : (record['updatedAt'] as string | undefined) ?? now,
    error:
      typeof record['error'] === 'string'
        ? (record['error'] as string)
        : (record['error'] as string | null | undefined) ?? null,
    metadata:
      typeof record['metadata'] === 'object' && record['metadata'] !== null
        ? (record['metadata'] as Record<string, unknown>)
        : null,
    logs: Array.isArray(record['logs'])
      ? (record['logs'] as unknown[]).filter((item): item is string => typeof item === 'string')
      : []
  };
};

