import type {
  MarketAvailability,
  MarketBar,
  MarketKlineSnapshot,
  MarketTickerSnapshot
} from '@features/dashboard/types';
import { resolveRequestUrl } from './config.js';
import { normalizeTimestampToUtc } from '../utils/timezone.js';

export interface MarketDataBarPayload {
  timestamp: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume?: number | null;
}

export interface MarketDataRangeResponsePayload {
  symbol: string;
  timeframe: string;
  count: number;
  items: MarketDataBarPayload[];
  start?: string | null;
  end?: string | null;
}

export interface MarketDataKlineResponsePayload {
  symbol: string;
  timeframe: string;
  interval_seconds: number;
  duration_seconds: number;
  count: number;
  items: MarketDataBarPayload[];
  end?: string | null;
}

export interface MarketDataAvailabilityPayload {
  symbol: string;
  data_type: string;
  file_count: number;
  total_size: number;
  start?: string | null;
  end?: string | null;
  status?: string | null;
  suggested_start?: string | null;
  suggested_end?: string | null;
  pending_backfill?: boolean;
  backfill_job_id?: string | null;
}

export interface MarketSubscriptionStartPayload {
  symbol: string;
  secType?: string | null;
  exchange?: string | null;
  currency?: string | null;
  primaryExchange?: string | null;
  localSymbol?: string | null;
  tradingClass?: string | null;
  multiplier?: number | string | null;
  contractMonth?: string | null;
  lastTradeDateOrContractMonth?: string | null;
  conId?: number | string | null;
  contract?: Record<string, unknown> | null;
  enable_dom?: boolean;
  enable_ticker?: boolean;
  enable_bars?: boolean;
  metadata?: Record<string, unknown> | null;
  ownerId?: string | null;
}

export interface MarketSubscriptionSnapshotsPayload {
  historical?: Record<string, unknown> | null;
  historical_bars?: Record<string, unknown>[] | null;
  bars?: Record<string, unknown> | null;
  ticker?: Record<string, unknown> | null;
  dom?: Record<string, unknown> | null;
  metadata?: Record<string, unknown> | null;
  [key: string]: unknown;
}

export interface MarketSubscriptionResponsePayload {
  subscription_id: string;
  status: string;
  stop_allowed?: boolean;
  symbol_state?: Record<string, unknown> | null;
  snapshot?: MarketSubscriptionSnapshotsPayload | null;
  snapshots?: MarketSubscriptionSnapshotsPayload | null;
  latest_bar?: Record<string, unknown> | null;
  latest_dom?: Record<string, unknown> | null;
  latest_ticker?: Record<string, unknown> | null;
  historical_bars?: Record<string, unknown>[] | null;
  subscribers?: Record<string, unknown>[] | null;
  features?: Record<string, unknown> | null;
  metadata?: Record<string, unknown> | null;
}

export class MarketApiError extends Error {
  constructor(message: string, public readonly status?: number) {
    super(message);
    this.name = 'MarketApiError';
  }
}

const fetchJson = async <T>(path: string, token: string, init?: RequestInit): Promise<T> => {
  const headers: HeadersInit = {
    Accept: 'application/json',
    ...(init?.headers ?? {}),
    Authorization: `Bearer ${token}`
  };
  if (init?.body && !(headers as Record<string, string>)['Content-Type']) {
    (headers as Record<string, string>)['Content-Type'] = 'application/json';
  }

  const response = await fetch(resolveRequestUrl(path), {
    ...init,
    headers
  });

  if (response.status === 401) {
    throw new MarketApiError('认证已失效，请重新登录', response.status);
  }
  if (!response.ok) {
    let detail = '请求行情服务失败';
    try {
      const payload = await response.json();
      if (payload && typeof payload === 'object' && typeof payload.detail === 'string') {
        detail = payload.detail;
      }
    } catch (error) {
      // 忽略解析错误，沿用默认文案
    }
    throw new MarketApiError(detail, response.status);
  }

  const text = await response.text();
  if (!text) {
    throw new MarketApiError('行情服务返回空响应', response.status);
  }

  try {
    return JSON.parse(text) as T;
  } catch (error) {
    throw new MarketApiError('解析行情服务响应失败', response.status);
  }
};

const coerceRecordArray = (value: unknown): Record<string, unknown>[] | null => {
  if (!Array.isArray(value)) {
    return null;
  }
  return value as Record<string, unknown>[];
};

const extractHistoricalBarsFromSubscription = (
  payload: MarketSubscriptionResponsePayload | null | undefined
): Record<string, unknown>[] | null => {
  if (!payload) {
    return null;
  }
  const direct = coerceRecordArray(payload.historical_bars ?? null);
  if (direct) {
    return direct;
  }
  const snapshotCandidates: unknown[] = [];
  if (payload.snapshot && typeof payload.snapshot === 'object') {
    snapshotCandidates.push(payload.snapshot);
  }
  if (payload.snapshots && typeof payload.snapshots === 'object') {
    snapshotCandidates.push(payload.snapshots);
  }
  for (const candidate of snapshotCandidates) {
    if (!candidate || typeof candidate !== 'object') {
      continue;
    }
    const container = candidate as Record<string, unknown>;
    const historicalBars = coerceRecordArray(container['historical_bars'] ?? null);
    if (historicalBars) {
      return historicalBars;
    }
    const historical = container['historical'];
    if (historical && typeof historical === 'object') {
      const historicalContainer = historical as Record<string, unknown>;
      const bars = coerceRecordArray(historicalContainer['bars'] ?? null);
      if (bars) {
        return bars;
      }
      const payloadBars = coerceRecordArray(historicalContainer['payload'] ?? null);
      if (payloadBars) {
        return payloadBars;
      }
    }
  }
  return null;
};

export const fetchMarketHistorical = async (
  token: string,
  params: {
    symbol: string;
    timeframe?: string | null;
    start?: string | null;
    end?: string | null;
  }
): Promise<MarketDataRangeResponsePayload> => {
  const searchParams = new URLSearchParams();
  searchParams.set('symbol', params.symbol);
  if (params.timeframe) {
    searchParams.set('timeframe', params.timeframe);
  }
  if (params.start) {
    searchParams.set('start', params.start);
  }
  if (params.end) {
    searchParams.set('end', params.end);
  }
  const query = searchParams.toString();
  const endpoint = query ? `/market/historical?${query}` : '/market/historical';
  return fetchJson<MarketDataRangeResponsePayload>(endpoint, token, { method: 'GET' });
};

export const fetchMarketKline = async (
  token: string,
  params: {
    symbol: string;
    intervalSeconds: number;
    durationSeconds: number;
    timeframe?: string | null;
    end?: string | null;
  }
): Promise<MarketDataKlineResponsePayload> => {
  const searchParams = new URLSearchParams();
  searchParams.set('symbol', params.symbol);
  searchParams.set('interval_seconds', params.intervalSeconds.toString());
  searchParams.set('duration_seconds', params.durationSeconds.toString());
  if (params.timeframe) {
    searchParams.set('timeframe', params.timeframe);
  }
  if (params.end) {
    searchParams.set('end', params.end);
  }
  const query = searchParams.toString();
  const endpoint = query ? `/market/kline?${query}` : '/market/kline';
  return fetchJson<MarketDataKlineResponsePayload>(endpoint, token, { method: 'GET' });
};

export const fetchMarketAvailability = async (
  token: string,
  params: { symbol: string; timeframe?: string | null; refresh?: boolean }
): Promise<MarketDataAvailabilityPayload> => {
  const searchParams = new URLSearchParams();
  searchParams.set('symbol', params.symbol);
  if (params.timeframe) {
    searchParams.set('timeframe', params.timeframe);
  }
  if (params.refresh) {
    searchParams.set('refresh', 'true');
  }
  const query = searchParams.toString();
  const endpoint = query ? `/market/availability?${query}` : '/market/availability';
  return fetchJson<MarketDataAvailabilityPayload>(endpoint, token, { method: 'GET' });
};

export const startMarketSubscription = async (
  token: string,
  payload: MarketSubscriptionStartPayload
): Promise<MarketSubscriptionResponsePayload> => {
  const normalizeString = (value: string | null | undefined): string | null => {
    if (typeof value !== 'string') {
      return null;
    }
    const trimmed = value.trim();
    return trimmed ? trimmed : null;
  };
  const normalizeUpper = (value: string | null | undefined): string | null => {
    const normalized = normalizeString(value);
    return normalized ? normalized.toUpperCase() : null;
  };
  const normalizeMultiplier = (
    value: number | string | null | undefined
  ): number | string | null => {
    if (typeof value === 'number') {
      return Number.isFinite(value) ? value : null;
    }
    if (typeof value === 'string') {
      const trimmed = value.trim();
      if (!trimmed) {
        return null;
      }
      const numeric = Number(trimmed);
      if (!Number.isNaN(numeric)) {
        return numeric;
      }
      return trimmed;
    }
    return null;
  };
  const normalizeExpiry = (value: string | null | undefined): string | null => {
    const normalized = normalizeString(value);
    if (!normalized) {
      return null;
    }
    return normalized.replace(/\s+/g, '');
  };
  const normalizeConId = (value: number | string | null | undefined): number | string | null => {
    if (typeof value === 'number') {
      if (!Number.isFinite(value)) {
        return null;
      }
      return Math.trunc(value);
    }
    if (typeof value === 'string') {
      const trimmed = value.trim();
      if (!trimmed) {
        return null;
      }
      const parsed = Number(trimmed);
      if (Number.isFinite(parsed)) {
        return Math.trunc(parsed);
      }
      return trimmed;
    }
    return null;
  };

  const normalizedSecType = normalizeUpper(payload.secType);
  const normalizedExchange = normalizeUpper(payload.exchange);
  const normalizedCurrency = normalizeUpper(payload.currency);
  const normalizedPrimaryExchange = normalizeUpper(payload.primaryExchange);
  const normalizedLocalSymbol = normalizeUpper(payload.localSymbol);
  const normalizedTradingClass = normalizeUpper(payload.tradingClass);
  const normalizedContractMonth = normalizeExpiry(payload.contractMonth);
  const normalizedLastTradeDateOrContractMonth = normalizeExpiry(
    payload.lastTradeDateOrContractMonth
  );
  const normalizedMultiplier = normalizeMultiplier(payload.multiplier);
  const normalizedConId = normalizeConId(payload.conId);

  const body: Record<string, unknown> = { symbol: payload.symbol };
  if (payload.enable_dom !== undefined) {
    body.enable_dom = payload.enable_dom;
  }
  if (payload.enable_ticker !== undefined) {
    body.enable_ticker = payload.enable_ticker;
  }
  if (payload.enable_bars !== undefined) {
    body.enable_bars = payload.enable_bars;
  }
  if (typeof payload.ownerId === 'string') {
    const trimmed = payload.ownerId.trim();
    if (trimmed) {
      body.owner_id = trimmed;
    }
  }
  if (normalizedSecType) {
    body.sec_type = normalizedSecType;
  }
  if (normalizedExchange) {
    body.exchange = normalizedExchange;
  }
  if (normalizedCurrency) {
    body.currency = normalizedCurrency;
  }
  if (normalizedLocalSymbol) {
    body.local_symbol = normalizedLocalSymbol;
  }
  if (normalizedPrimaryExchange) {
    body.primary_exchange = normalizedPrimaryExchange;
  }
  if (payload.contract && typeof payload.contract === 'object') {
    body.contract = JSON.parse(JSON.stringify(payload.contract));
  }

  const mergeMetadata = (
    base: Record<string, unknown> | undefined,
    additions: Record<string, unknown>
  ): Record<string, unknown> => {
    const next: Record<string, unknown> = { ...(base ?? {}) };
    for (const [key, value] of Object.entries(additions)) {
      if (value === undefined || value === null || value === '') {
        continue;
      }
      next[key] = value;
    }
    return next;
  };

  let metadata = payload.metadata ? { ...payload.metadata } : undefined;
  if (normalizedSecType === 'FUT') {
    const futuresMetadata: Record<string, unknown> = {};
    const expiry = normalizedLastTradeDateOrContractMonth ?? normalizedContractMonth;
    if (expiry) {
      futuresMetadata.lastTradeDateOrContractMonth = expiry;
      if (!normalizedLastTradeDateOrContractMonth && normalizedContractMonth) {
        futuresMetadata.contractMonth = normalizedContractMonth;
      }
    } else if (normalizedContractMonth) {
      futuresMetadata.contractMonth = normalizedContractMonth;
    }
    if (normalizedTradingClass) {
      futuresMetadata.tradingClass = normalizedTradingClass;
    }
    if (normalizedLocalSymbol) {
      futuresMetadata.localSymbol = normalizedLocalSymbol;
    }
    if (normalizedMultiplier !== null) {
      futuresMetadata.multiplier = normalizedMultiplier;
    }
    if (Object.keys(futuresMetadata).length > 0) {
      metadata = mergeMetadata(metadata, futuresMetadata);
    }
  }
  if (normalizedConId !== null) {
    metadata = mergeMetadata(metadata, { con_id: normalizedConId });
  }
  if (metadata && Object.keys(metadata).length > 0) {
    body.metadata = metadata;
  }
  return fetchJson<MarketSubscriptionResponsePayload>(
    '/market/subscription/start',
    token,
    {
      method: 'POST',
      body: JSON.stringify(body)
    }
  );
};

const bootstrapSubscriptionTasks = new Map<string, Promise<MarketSubscriptionResponsePayload | null>>();

const buildSubscriptionCacheKey = (symbol: string, timeframe: string | null): string =>
  `${symbol}::${timeframe ?? ''}`;

const ensureInitialMarketSubscription = (
  token: string,
  params: { symbol: string; timeframe: string | null; ownerId?: string | null }
): Promise<MarketSubscriptionResponsePayload | null> => {
  const key = buildSubscriptionCacheKey(params.symbol, params.timeframe);
  const existingTask = bootstrapSubscriptionTasks.get(key);
  if (existingTask) {
    return existingTask;
  }
  const task = (async () => {
    try {
      return await startMarketSubscription(token, {
        symbol: params.symbol,
        enable_dom: true,
        enable_ticker: true,
        enable_bars: true,
        metadata: params.timeframe ? { timeframe: params.timeframe } : undefined,
        ownerId: params.ownerId ?? undefined
      });
    } catch (error) {
      bootstrapSubscriptionTasks.delete(key);
      if (error instanceof MarketApiError && error.status === 503) {
        return null;
      }
      throw error;
    }
  })();
  bootstrapSubscriptionTasks.set(key, task);
  return task;
};

export const dedupeMarketBars = (bars: MarketBar[]): MarketBar[] => {
  if (!Array.isArray(bars) || bars.length <= 1) {
    return Array.isArray(bars) ? [...bars] : [];
  }

  const merged = new Map<string, MarketBar>();

  for (const bar of bars) {
    if (!bar || typeof bar.timestamp !== 'string') {
      continue;
    }
    merged.set(bar.timestamp, bar);
  }

  return Array.from(merged.values()).sort(
    (left, right) => Date.parse(left.timestamp) - Date.parse(right.timestamp)
  );
};

const buildKlineFromHistoricalBars = (
  symbol: string,
  timeframe: string | null,
  intervalSeconds: number,
  durationSeconds: number,
  bars: unknown
): MarketKlineSnapshot | null => {
  if (!Array.isArray(bars) || bars.length === 0) {
    return null;
  }
  const normalizedBars = dedupeMarketBars(
    bars
      .map((item) => mapMarketBar(item as MarketDataBarPayload))
      .filter((bar): bar is MarketBar => Boolean(bar))
  );
  if (!normalizedBars.length) {
    return null;
  }
  return {
    symbol,
    timeframe: timeframe ?? '',
    intervalSeconds,
    durationSeconds,
    bars: normalizedBars,
    end: normalizedBars[normalizedBars.length - 1]?.timestamp ?? null
  };
};

export const mapMarketBar = (payload: MarketDataBarPayload): MarketBar | null => {
  const timestamp = normalizeTimestampToUtc(payload.timestamp);
  if (!timestamp) {
    return null;
  }
  return {
    timestamp,
    open: Number(payload.open ?? 0),
    high: Number(payload.high ?? payload.open ?? 0),
    low: Number(payload.low ?? payload.open ?? 0),
    close: Number(payload.close ?? payload.open ?? 0),
    volume: payload.volume ?? null
  };
};

export const mapMarketKline = (payload: MarketDataKlineResponsePayload): MarketKlineSnapshot => {
  const bars = dedupeMarketBars(
    (payload.items ?? [])
      .map(mapMarketBar)
      .filter((bar): bar is MarketBar => Boolean(bar))
  );
  return {
    symbol: payload.symbol,
    timeframe: payload.timeframe,
    intervalSeconds: payload.interval_seconds,
    durationSeconds: payload.duration_seconds,
    bars,
    end: normalizeTimestampToUtc(payload.end) ?? (bars.length ? bars[bars.length - 1]!.timestamp : null)
  };
};

export const mapMarketAvailability = (
  payload: MarketDataAvailabilityPayload,
  refreshedAt: Date
): MarketAvailability => ({
  symbol: payload.symbol,
  timeframe: payload.data_type,
  fileCount: payload.file_count,
  totalSize: payload.total_size,
  start: normalizeTimestampToUtc(payload.start) ?? null,
  end: normalizeTimestampToUtc(payload.end) ?? null,
  refreshedAt: refreshedAt.toISOString(),
  status: (payload.status ?? 'ready') as MarketAvailability['status'],
  suggestedStart: normalizeTimestampToUtc(payload.suggested_start) ?? null,
  suggestedEnd: normalizeTimestampToUtc(payload.suggested_end) ?? null,
  pendingBackfill: payload.pending_backfill ?? false,
  backfillJobId: payload.backfill_job_id ?? null
});

export const deriveTickerFromKline = (
  snapshot: MarketKlineSnapshot
): MarketTickerSnapshot | null => {
  if (!snapshot.bars.length) {
    return null;
  }
  const lastBar = snapshot.bars[snapshot.bars.length - 1];
  const previous = snapshot.bars.length > 1 ? snapshot.bars[snapshot.bars.length - 2] : undefined;
  const reference = previous?.close ?? lastBar.open;
  const last = lastBar.close;
  const change = reference !== undefined ? last - reference : null;
  const changePercent = change !== null && reference ? (change / reference) * 100 : null;
  return {
    symbol: snapshot.symbol,
    last,
    close: reference ?? null,
    change,
    changePercent,
    updatedAt: lastBar.timestamp
  };
};

export interface MarketSnapshotResult {
  kline: MarketKlineSnapshot | null;
  availability: MarketAvailability | null;
  ticker: MarketTickerSnapshot | null;
}

const timeframeWindow: Record<string, { intervalSeconds: number; durationSeconds: number }> = {
  '1m': { intervalSeconds: 60, durationSeconds: 60 * 60 },
  '5m': { intervalSeconds: 300, durationSeconds: 6 * 60 * 60 },
  '15m': { intervalSeconds: 900, durationSeconds: 24 * 60 * 60 },
  '1h': { intervalSeconds: 3600, durationSeconds: 7 * 24 * 60 * 60 },
  '4h': { intervalSeconds: 4 * 3600, durationSeconds: 30 * 24 * 60 * 60 },
  '1d': { intervalSeconds: 24 * 3600, durationSeconds: 180 * 24 * 60 * 60 }
};

const durationPresetSeconds: Record<string, number> = {
  '1H': 60 * 60,
  '3H': 3 * 60 * 60,
  '1D': 24 * 60 * 60,
  '1W': 7 * 24 * 60 * 60,
  '1M': 30 * 24 * 60 * 60
};

export const resolveDurationSeconds = (value: string | null | undefined): number | null => {
  if (!value) {
    return null;
  }
  const upper = value.toUpperCase();
  return durationPresetSeconds[upper] ?? null;
};

export const resolveAggregationWindow = (
  timeframe: string | null | undefined
): { intervalSeconds: number; durationSeconds: number } => {
  if (!timeframe) {
    return timeframeWindow['5m'];
  }
  return timeframeWindow[timeframe] ?? timeframeWindow['5m'];
};

export const loadMarketSnapshot = async (
  token: string,
  params: {
    symbol: string;
    timeframe?: string | null;
    intervalSeconds?: number;
    durationSeconds?: number;
    refreshAvailability?: boolean;
    requireRealtime?: boolean;
    ownerId?: string | null;
  }
): Promise<MarketSnapshotResult> => {
  const window = resolveAggregationWindow(params.timeframe ?? null);
  const intervalSeconds = params.intervalSeconds ?? window.intervalSeconds;
  const durationSeconds = params.durationSeconds ?? window.durationSeconds;
  const timeframe = params.timeframe ?? null;

  let datasetMissing = false;

  let historicalPayload: MarketDataRangeResponsePayload | null = null;

  const rangeEnd = new Date();
  const rangeStart = new Date(rangeEnd.getTime() - durationSeconds * 1000);

  try {
    historicalPayload = await fetchMarketHistorical(token, {
      symbol: params.symbol,
      timeframe,
      start: rangeStart.toISOString(),
      end: rangeEnd.toISOString()
    });
  } catch (error) {
    if (error instanceof MarketApiError) {
      if (error.status === 404) {
        datasetMissing = true;
      } else if (error.status === 503) {
        // service unavailable, fall through with empty snapshot
      } else {
        throw error;
      }
    } else {
      throw error;
    }
  }

  let kline = historicalPayload
    ? buildKlineFromHistoricalBars(
        params.symbol,
        timeframe,
        intervalSeconds,
        durationSeconds,
        historicalPayload.items
      )
    : null;

  let subscriptionPayload: MarketSubscriptionResponsePayload | null = null;

  if (params.requireRealtime) {
    try {
      subscriptionPayload = await ensureInitialMarketSubscription(token, {
        symbol: params.symbol,
        timeframe,
        ownerId: params.ownerId ?? null
      });
    } catch (error) {
      if (error instanceof MarketApiError) {
        console.warn('启动行情订阅失败：', error.message);
      } else {
        console.warn('启动行情订阅失败：', error);
      }
      throw error;
    }
  }

  const subscriptionHistoricalBars = extractHistoricalBarsFromSubscription(
    subscriptionPayload
  );

  if (!kline && subscriptionHistoricalBars) {
    kline = buildKlineFromHistoricalBars(
      params.symbol,
      timeframe,
      intervalSeconds,
      durationSeconds,
      subscriptionHistoricalBars
    );
  }

  const availability = datasetMissing
    ? {
        symbol: params.symbol,
        timeframe: params.timeframe ?? (kline?.timeframe ?? 'unknown'),
        fileCount: 0,
        totalSize: 0,
        start: null,
        end: null,
        refreshedAt: new Date().toISOString(),
        status: 'missing' as const,
        suggestedStart: null,
        suggestedEnd: null,
        pendingBackfill: false,
        backfillJobId: null
      }
    : null;
  const ticker = kline ? deriveTickerFromKline(kline) : null;
  return { kline, availability, ticker };
};

export interface MarketSubscriptionStreamSubscriberPayload {
  ownerId: string;
  referenceCount: number | null;
  metadata?: Record<string, unknown> | null;
  source?: string;
  name?: string | null;
  subscribedAt?: string | null;
  features?: Record<string, boolean> | null;
}

export interface MarketSubscriptionStreamPayload {
  subscriptionId: string;
  streamType: 'dom' | 'ticker' | 'bars';
  enabled?: boolean | null;
  ownerCount: number;
  totalReferences?: number | null;
  metadata?: Record<string, unknown> | null;
  subscribers: MarketSubscriptionStreamSubscriberPayload[];
  requestId?: string | null;
  features?: Record<string, unknown> | null;
}

export interface ActiveSubscriptionSummaryPayload {
  subscriptionId: string;
  symbol: string;
  secType?: string | null;
  exchange?: string | null;
  currency?: string | null;
  localSymbol?: string | null;
  timeframe?: string | null;
  enableDom?: boolean | null;
  enableTicker?: boolean | null;
  enableBars?: boolean | null;
  startedAt?: string | null;
  ownerCount?: number | null;
  owners?: string[] | null;
  metadata?: Record<string, unknown> | null;
  sources?: string[] | null;
  streams: MarketSubscriptionStreamPayload[];
  features?: Record<string, unknown> | null;
}

export interface StrategyMarketDataEventPayload {
  subscriptions?: ActiveSubscriptionSummaryPayload[] | null;
  telemetry?: Record<string, unknown> | null;
  updated_at?: string | null;
  updatedAt?: string | null;
  status?: 'idle' | 'updating' | string;
  error?: string | null;
  message?: string | null;
}

// Precise payload type for the backend response of active subscriptions
interface ActiveSubscriptionResponseSubscriberItem {
  owner_id?: string | null;
  reference_count?: number | null;
  metadata?: Record<string, unknown> | null;
  source?: string | null;
  name?: string | null;
  subscribed_at?: string | number | null;
  features?: Record<string, unknown> | null;
}

interface ActiveSubscriptionResponseStreamItem {
  subscription_id?: string | null;
  stream_type?: string | null;
  enabled?: boolean | null;
  owner_count?: number | null;
  total_references?: number | null;
  metadata?: Record<string, unknown> | null;
  subscribers?: ActiveSubscriptionResponseSubscriberItem[] | null;
  request_id?: string | number | null;
  features?: Record<string, unknown> | null;
}

const normalizeRequestId = (value: unknown): string | null => {
  if (typeof value === 'number' && Number.isFinite(value)) {
    return String(value);
  }
  if (typeof value === 'string') {
    const trimmed = value.trim();
    return trimmed ? trimmed : null;
  }
  return null;
};

const normalizeSubscribedAt = (value: unknown): string | null => {
  if (typeof value === 'number' && Number.isFinite(value)) {
    const millis = value > 1e12 ? value : value * 1000;
    return new Date(millis).toISOString();
  }
  if (typeof value === 'string') {
    const trimmed = value.trim();
    if (!trimmed) {
      return null;
    }
    const numeric = Number(trimmed);
    if (Number.isFinite(numeric)) {
      const millis = numeric > 1e12 ? numeric : numeric * 1000;
      return new Date(millis).toISOString();
    }
    return normalizeTimestampToUtc(trimmed);
  }
  return null;
};

interface ActiveSubscriptionResponseItem {
  subscription_id: string;
  symbol: string;
  sec_type?: string | null;
  exchange?: string | null;
  currency?: string | null;
  local_symbol?: string | null;
  timeframe?: string | null;
  enable_dom?: boolean | null;
  enable_ticker?: boolean | null;
  enable_bars?: boolean | null;
  started_at?: string | null;
  owner_count?: number | null;
  owners?: string[] | null;
  metadata?: Record<string, unknown> | null;
  streams?: ActiveSubscriptionResponseStreamItem[] | null;
  // Optional sources from backend; normalize below if present
  sources?: unknown[] | null;
  features?: Record<string, unknown> | null;
}

export const listActiveSubscriptions = async (
  token: string
): Promise<ActiveSubscriptionSummaryPayload[]> => {
  const raw = await fetchJson<ActiveSubscriptionResponseItem[]>(
    '/market/subscription/active',
    token,
    { method: 'GET' }
  );
  if (!Array.isArray(raw)) {
    return [];
  }
  const isRecord = (value: unknown): value is Record<string, unknown> =>
    Boolean(value) && typeof value === 'object' && !Array.isArray(value);

  const normalizeStreamType = (value: unknown): 'dom' | 'ticker' | 'bars' => {
    if (typeof value !== 'string') {
      return 'dom';
    }
    const token = value.trim().toLowerCase();
    if (token === 'ticker' || token === 'bars') {
      return token;
    }
    return 'dom';
  };

  const toSubscriber = (
    subscriber: ActiveSubscriptionResponseSubscriberItem
  ): MarketSubscriptionStreamSubscriberPayload | null => {
    const ownerId = typeof subscriber.owner_id === 'string'
      ? subscriber.owner_id.trim()
      : subscriber.owner_id != null
        ? String(subscriber.owner_id)
        : '';
    if (!ownerId) {
      return null;
    }
    const referenceCount =
      typeof subscriber.reference_count === 'number' && Number.isFinite(subscriber.reference_count)
        ? subscriber.reference_count
        : null;
    const metadata = isRecord(subscriber.metadata) ? subscriber.metadata : null;
    const source =
      typeof subscriber.source === 'string' && subscriber.source.trim()
        ? subscriber.source.trim()
        : undefined;
    const nameCandidate =
      typeof subscriber.name === 'string' && subscriber.name.trim()
        ? subscriber.name.trim()
        : null;
    const subscribedAt = normalizeSubscribedAt(subscriber.subscribed_at);
    const features = isRecord(subscriber.features)
      ? Object.entries(subscriber.features).reduce<Record<string, boolean>>(
          (accumulator, [key, value]) => {
            if (typeof key === 'string') {
              accumulator[key] = Boolean(value);
            }
            return accumulator;
          },
          {}
        )
      : null;
    const normalizedFeatures =
      features && Object.keys(features).length > 0 ? features : null;
    return {
      ownerId,
      referenceCount,
      metadata: metadata ?? undefined,
      source,
      name: nameCandidate,
      subscribedAt,
      features: normalizedFeatures ?? undefined
    };
  };

  const toStream = (
    item: ActiveSubscriptionResponseItem,
    stream: ActiveSubscriptionResponseStreamItem
  ): MarketSubscriptionStreamPayload => {
    const subscriptionId = String(
      stream.subscription_id ?? item.subscription_id ?? ''
    );
    const subscribersRaw = Array.isArray(stream.subscribers)
      ? stream.subscribers
      : [];
    const subscribers = subscribersRaw
      .map((entry) => toSubscriber(entry))
      .filter(
        (entry): entry is MarketSubscriptionStreamSubscriberPayload => entry !== null
      );
    const streamType = normalizeStreamType(stream.stream_type);
    const ownerCount =
      typeof stream.owner_count === 'number' && Number.isFinite(stream.owner_count)
        ? stream.owner_count
        : subscribers.length;
    const totalReferences =
      typeof stream.total_references === 'number' && Number.isFinite(stream.total_references)
        ? stream.total_references
        : null;
    const metadata = isRecord(stream.metadata) ? stream.metadata : null;
    const requestId = normalizeRequestId(stream.request_id);
    const enabled =
      typeof stream.enabled === 'boolean'
        ? stream.enabled
        : typeof stream.enabled === 'number' && Number.isFinite(stream.enabled)
          ? Boolean(stream.enabled)
          : null;
    const features = isRecord(stream.features) ? stream.features : null;
    return {
      subscriptionId,
      streamType,
      enabled,
      ownerCount,
      totalReferences,
      metadata: metadata ?? undefined,
      subscribers,
      requestId,
      features: features ?? undefined
    };
  };

  return raw.map((item) => {
    const streamsRaw = Array.isArray(item.streams) ? item.streams : [];
    const streams = streamsRaw.map((stream) => toStream(item, stream));
    const uniqueOwners = new Set<string>();
    for (const stream of streams) {
      for (const subscriber of stream.subscribers) {
        uniqueOwners.add(subscriber.ownerId);
      }
    }
    const sourcesRaw: unknown[] = Array.isArray(item.sources) ? item.sources : [];
    const sources = sourcesRaw
      .map((value: unknown) => (typeof value === 'string' ? value.trim() : ''))
      .filter((value: string) => Boolean(value));
    const ownerList = Array.isArray(item.owners)
      ? item.owners
          .map((value) => String(value))
          .filter((value) => Boolean(value))
      : Array.from(uniqueOwners);
    const ownerCount =
      typeof item.owner_count === 'number' && Number.isFinite(item.owner_count)
        ? item.owner_count
        : uniqueOwners.size;
    const metadata = isRecord(item.metadata) ? item.metadata : null;
    const features = isRecord(item.features) ? item.features : null;
    const enableDom =
      item.enable_dom ??
      (streams.some((stream) => stream.streamType === 'dom' && (stream.enabled || stream.ownerCount > 0))
        ? true
        : null);
    const enableTicker =
      item.enable_ticker ??
      (streams.some((stream) => stream.streamType === 'ticker' && (stream.enabled || stream.ownerCount > 0))
        ? true
        : null);
    const enableBars =
      item.enable_bars ??
      (streams.some((stream) => stream.streamType === 'bars' && (stream.enabled || stream.ownerCount > 0))
        ? true
        : null);
    return {
      subscriptionId: String(item.subscription_id ?? ''),
      symbol: String(item.symbol ?? ''),
      secType: item.sec_type ?? null,
      exchange: item.exchange ?? null,
      currency: item.currency ?? null,
      localSymbol: item.local_symbol ?? null,
      timeframe: item.timeframe ?? null,
      enableDom,
      enableTicker,
      enableBars,
      startedAt: item.started_at ?? null,
      ownerCount,
      owners: ownerList.length > 0 ? ownerList : null,
      metadata: metadata ?? null,
      sources: sources.length > 0 ? sources : null,
      streams,
      features: features ?? null
    };
  });
};

export const stopMarketSubscription = async (
  token: string,
  subscriptionId: string,
  ownerId?: string | null
): Promise<{ subscriptionId: string }> => {
  const body: Record<string, unknown> = { subscription_id: subscriptionId };
  if (ownerId && ownerId.trim()) {
    body.owner_id = ownerId;
  }
  const raw = await fetchJson<{ subscription_id?: string }>(
    '/market/subscription/stop',
    token,
    {
      method: 'POST',
      body: JSON.stringify(body)
    }
  );
  return { subscriptionId: String(raw?.subscription_id ?? subscriptionId) };
};
