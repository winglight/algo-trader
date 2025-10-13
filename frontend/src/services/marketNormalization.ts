import type {
  DepthEntry,
  DepthSnapshot,
  MarketBar,
  MarketKlineSnapshot,
  MarketTickerSnapshot
} from '@features/dashboard/types';
import { mapMarketBar } from './marketApi';

type NullableNumber = number | null | undefined;

interface DepthPayloadLevel {
  price?: NullableNumber;
  size?: NullableNumber;
}

interface DepthEventPayload {
  symbol?: string;
  bids?: DepthPayloadLevel[];
  asks?: DepthPayloadLevel[];
  mid_price?: NullableNumber;
  spread?: NullableNumber;
  timestamp?: string;
}

interface TickerEventPayload {
  symbol?: string;
  bid?: NullableNumber;
  ask?: NullableNumber;
  last?: NullableNumber;
  last_size?: NullableNumber;
  close?: NullableNumber;
  mid_price?: NullableNumber;
  spread?: NullableNumber;
  timestamp?: string;
}

interface BarEventPayload {
  symbol?: string;
  timeframe?: string;
  duration?: string | number | null;
  bars?: unknown;
  bar?: unknown;
  is_snapshot?: boolean;
}

type PartialBarPayload = Record<string, unknown> | null | undefined;

export interface NormalizeBarEventContext {
  symbol?: string | null;
  timeframe?: string | null;
  intervalSeconds: number;
  durationSeconds: number;
}

export interface NormalizedBarEvent {
  snapshot?: MarketKlineSnapshot;
  bar?: MarketBar;
  symbol?: string;
  timeframe?: string;
  intervalSeconds: number;
  durationSeconds: number;
}

const toNumber = (value: NullableNumber): number | null => {
  if (typeof value !== 'number') {
    return null;
  }
  if (!Number.isFinite(value)) {
    return null;
  }
  return value;
};

const toDepthEntries = (levels?: DepthPayloadLevel[]): DepthEntry[] => {
  if (!Array.isArray(levels)) {
    return [];
  }
  const result: DepthEntry[] = [];
  for (const level of levels) {
    if (!level || typeof level !== 'object') {
      continue;
    }
    const price = toNumber(level.price);
    const size = toNumber(level.size);
    if (price === null || size === null) {
      continue;
    }
    result.push({ price, size });
  }
  return result;
};

const mapBarPayload = (value: PartialBarPayload): MarketBar | null => {
  if (!value || typeof value !== 'object') {
    return null;
  }
  const payload = value as Record<string, unknown>;
  const timestamp = typeof payload.timestamp === 'string' ? payload.timestamp : null;
  if (!timestamp) {
    return null;
  }
  const parseNumeric = (input: unknown, fallback: number | null = null): number | null => {
    if (typeof input === 'number') {
      return toNumber(input);
    }
    if (typeof input === 'string') {
      const parsed = Number(input);
      return toNumber(Number.isFinite(parsed) ? parsed : null);
    }
    return fallback;
  };

  const open = parseNumeric(payload.open, 0) ?? 0;
  const high = parseNumeric(payload.high, open) ?? open;
  const low = parseNumeric(payload.low, open) ?? open;
  const close = parseNumeric(payload.close, open) ?? open;
  const volume = parseNumeric(payload.volume);

  return mapMarketBar({
    timestamp,
    open,
    high,
    low,
    close,
    volume: volume ?? null
  });
};

export const normalizeDepthPayload = (
  data: unknown,
  targetSymbol?: string | null
): DepthSnapshot | null => {
  if (!data || typeof data !== 'object') {
    return null;
  }
  const payload = data as DepthEventPayload;
  if (targetSymbol && payload.symbol && payload.symbol !== targetSymbol) {
    return null;
  }
  const bids = toDepthEntries(payload.bids).slice(0, 5);
  const asks = toDepthEntries(payload.asks).slice(0, 5);
  if (!bids.length && !asks.length) {
    return null;
  }
  const symbol = payload.symbol ?? targetSymbol ?? undefined;
  return {
    bids,
    asks,
    midPrice: toNumber(payload.mid_price),
    spread: toNumber(payload.spread),
    symbol,
    updatedAt: payload.timestamp ?? new Date().toISOString()
  };
};

export const normalizeTickerPayload = (
  data: unknown,
  targetSymbol?: string | null
): MarketTickerSnapshot | null => {
  if (!data || typeof data !== 'object') {
    return null;
  }
  const payload = data as TickerEventPayload;
  if (targetSymbol && payload.symbol && payload.symbol !== targetSymbol) {
    return null;
  }
  const bid = toNumber(payload.bid);
  const ask = toNumber(payload.ask);
  const last = toNumber(payload.last);
  const close = toNumber(payload.close);
  const change = last !== null && close !== null ? last - close : null;
  const changePercent = change !== null && close ? (change / close) * 100 : null;
  const spread =
    payload.spread != null
      ? toNumber(payload.spread)
      : bid !== null && ask !== null
      ? Math.abs(ask - bid)
      : null;
  return {
    symbol: payload.symbol ?? targetSymbol ?? '',
    bid,
    ask,
    last,
    lastSize: toNumber(payload.last_size),
    close,
    midPrice: toNumber(payload.mid_price),
    spread,
    change,
    changePercent,
    updatedAt: payload.timestamp ?? new Date().toISOString()
  };
};

export const normalizeBarEventPayload = (
  data: unknown,
  context: NormalizeBarEventContext
): NormalizedBarEvent | null => {
  if (!data || typeof data !== 'object') {
    return null;
  }
  const payload = data as BarEventPayload;
  const resolvedSymbol =
    typeof payload.symbol === 'string' && payload.symbol.trim()
      ? payload.symbol.trim()
      : context.symbol ?? undefined;
  const resolvedTimeframe =
    typeof payload.timeframe === 'string' && payload.timeframe.trim()
      ? payload.timeframe.trim()
      : context.timeframe ?? undefined;

  const result: NormalizedBarEvent = {
    symbol: resolvedSymbol,
    timeframe: resolvedTimeframe,
    intervalSeconds: context.intervalSeconds,
    durationSeconds: context.durationSeconds
  };

  const barsValue = Array.isArray(payload.bars) ? payload.bars : null;
  if (barsValue && barsValue.length) {
    const bars: MarketBar[] = [];
    for (const item of barsValue) {
      const mapped = mapBarPayload(item as PartialBarPayload);
      if (mapped) {
        bars.push(mapped);
      }
    }
    if (bars.length) {
      result.snapshot = {
        symbol: resolvedSymbol ?? context.symbol ?? '',
        timeframe: resolvedTimeframe ?? context.timeframe ?? '',
        intervalSeconds: context.intervalSeconds,
        durationSeconds: context.durationSeconds,
        bars,
        end: bars[bars.length - 1]?.timestamp ?? null
      };
      return result;
    }
  }

  const singleBar = mapBarPayload(payload.bar as PartialBarPayload);
  if (singleBar) {
    result.bar = singleBar;
    return result;
  }

  return null;
};

export type { NullableNumber };
