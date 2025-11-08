import { resolveRequestUrl } from './config.js';
import type { StrategySummary } from '@features/backtest/types';

interface StrategyRecordPayload {
  id?: string;
  strategy_id?: string;
  strategyId?: string;
  name?: string;
  title?: string;
  description?: string;
  file_path?: string;
  filePath?: string;
  symbol?: string;
  primary_symbol?: string;
  primarySymbol?: string;
  market_data_streams?: unknown;
  marketDataStreams?: unknown;
  required_market_data_streams?: unknown;
  requiredMarketDataStreams?: unknown;
  metadata?: Record<string, unknown> | null;
  [key: string]: unknown;
}

interface StrategyListResponsePayload {
  strategies?: StrategyRecordPayload[];
  items?: StrategyRecordPayload[];
  data?: StrategyRecordPayload[];
  [key: string]: unknown;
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
    throw new Error('STRATEGY_API_REQUEST_FAILED');
  }
  const text = await response.text();
  if (!text) {
    throw new Error('STRATEGY_API_EMPTY_RESPONSE');
  }
  return JSON.parse(text) as T;
};

const toStringArray = (value: unknown): string[] => {
  if (!value) {
    return [];
  }
  if (Array.isArray(value)) {
    return value
      .map((entry) => (typeof entry === 'string' ? entry : null))
      .filter((entry): entry is string => Boolean(entry));
  }
  if (typeof value === 'string') {
    return value
      .split(',')
      .map((token) => token.trim())
      .filter(Boolean);
  }
  return [];
};

const pickString = (value: unknown): string | null => {
  if (typeof value === 'string') {
    const trimmed = value.trim();
    return trimmed.length > 0 ? trimmed : null;
  }
  return null;
};

const mapStrategyRecord = (payload: StrategyRecordPayload): StrategySummary => {
  const id =
    pickString(payload.id) ??
    pickString(payload.strategy_id) ??
    pickString(payload.strategyId) ??
    pickString(payload.name) ??
    `strategy-${Date.now()}`;

  const name = pickString(payload.name) ?? id;
  const title = pickString(payload.title) ?? pickString(payload['display_name']);
  const description = pickString(payload.description);
  const symbol = pickString(payload.symbol) ?? pickString(payload.primary_symbol) ?? pickString(payload.primarySymbol);

  const marketStreams = toStringArray(
    payload.market_data_streams ?? payload.marketDataStreams ?? payload.required_market_data_streams
  );
  const requiredStreams = toStringArray(
    payload.required_market_data_streams ?? payload.requiredMarketDataStreams ?? marketStreams
  );

  return {
    id,
    name,
    title: title ?? null,
    description: description ?? null,
    symbol: symbol ?? null,
    marketDataStreams: marketStreams,
    requiredMarketDataStreams: requiredStreams,
    metadata: payload.metadata ?? null
  };
};

export const listStrategies = async (token: string): Promise<StrategySummary[]> => {
  // 优先尝试新的约定路径 `/strategy`，若后端未提供（404），回退到 `/strategies`
  const headers = resolveHeaders(token);

  const tryParse = async (resp: Response): Promise<StrategyListResponsePayload> => {
    if (!resp.ok) {
      throw new Error('STRATEGY_API_REQUEST_FAILED');
    }
    const text = await resp.text();
    if (!text) {
      throw new Error('STRATEGY_API_EMPTY_RESPONSE');
    }
    return JSON.parse(text) as StrategyListResponsePayload;
  };

  let response = await fetch(resolveRequestUrl('/strategy'), { headers });
  if (response.status === 404) {
    response = await fetch(resolveRequestUrl('/strategies'), { headers });
  }

  const json = await tryParse(response);
  const collection = json.strategies ?? json.items ?? json.data ?? [];
  return collection.map(mapStrategyRecord);
};

