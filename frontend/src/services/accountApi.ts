import type { AccountSummary, PositionItem } from '@features/dashboard/types';
import { normalizePriceByTick } from '@features/dashboard/utils/priceFormatting';
import { resolveRequestUrl } from './config.js';

export interface AccountSummaryPayload {
  account: string;
  currency: string | null;
  updated_at: string;
  fields: Record<string, { value: string | null; currency: string | null }>;
  metrics: Record<string, number>;
}

export interface AccountPositionsPayload {
  account: string;
  currency: string | null;
  updated_at: string;
  positions: Array<{
    account: string;
    contract_id: number | null;
    symbol: string | null;
    sec_type: string | null;
    exchange: string | null;
    currency: string | null;
    position: number;
    avg_cost: number;
    market_price?: number | null;
    marketPrice?: number | null;
    market?: number | null;
    last_price?: number | null;
    lastPrice?: number | null;
    mark_price?: number | null;
    markPrice?: number | null;
    unrealized_pnl?: number | null;
    unrealizedPnL?: number | null;
  }>;
  count: number;
}

export class AccountApiError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'AccountApiError';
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
    throw new AccountApiError('认证已失效，请重新登录');
  }
  if (!response.ok) {
    throw new AccountApiError('请求账户服务失败');
  }

  const text = await response.text();
  if (!text) {
    throw new AccountApiError('账户服务返回空响应');
  }
  try {
    return JSON.parse(text) as T;
  } catch (error) {
    throw new AccountApiError('解析账户服务响应失败');
  }
};

const metric = (metrics: Record<string, number>, keys: string[], fallback = 0): number => {
  for (const key of keys) {
    const value = metrics[key];
    if (typeof value === 'number' && Number.isFinite(value)) {
      return value;
    }
  }
  return fallback;
};

const optionalMetric = (metrics: Record<string, number>, keys: string[]): number | null => {
  for (const key of keys) {
    const value = metrics[key];
    if (typeof value === 'number' && Number.isFinite(value)) {
      return value;
    }
  }
  return null;
};

export const mapAccountSummary = (payload: AccountSummaryPayload): AccountSummary => {
  const metrics = payload.metrics ?? {};
  const equity = metric(metrics, ['NetLiquidation', 'EquityWithLoanValue']);
  const available = metric(metrics, ['AvailableFunds', 'ExcessLiquidity'], equity);
  const balance = metric(metrics, ['TotalCashValue', 'CashBalance'], equity);
  const marginUsed = metric(
    metrics,
    ['InitialMarginRequirement', 'FullInitMarginReq', 'MaintenanceMargin'],
    Math.max(equity - available, 0)
  );
  const realized = metric(metrics, ['RealizedPnL']);
  const unrealized = metric(metrics, ['UnrealizedPnL']);
  const realizedToday = optionalMetric(metrics, ['DailyPnL', 'RealizedPnLToday', 'PnLDay']);
  const marginRatio = equity > 0 ? marginUsed / equity : 0;

  return {
    accountId: payload.account,
    currency: payload.currency,
    balance,
    equity,
    available,
    marginUsed,
    pnlRealized: realized,
    pnlUnrealized: unrealized,
    pnlRealizedToday: realizedToday,
    marginRatio,
    updatedAt: payload.updated_at
  };
};

const parseNumber = (value: unknown): number | null => {
  if (value == null) {
    return null;
  }
  const numeric = typeof value === 'number' ? value : Number(value);
  if (!Number.isFinite(numeric)) {
    return null;
  }
  return numeric;
};

export const mapAccountPositions = (payload: AccountPositionsPayload): PositionItem[] => {
  return payload.positions.map((position) => {
    const size = Number(position.position ?? 0);
    const direction = size >= 0 ? 'long' : 'short';
    const quantity = Math.abs(size);
    const avgCost = parseNumber(position.avg_cost) ?? 0;

    const markPriceCandidate =
      parseNumber(position.market_price) ??
      parseNumber(position.marketPrice) ??
      parseNumber(position.mark_price) ??
      parseNumber(position.markPrice) ??
      parseNumber(position.market) ??
      parseNumber(position.last_price) ??
      parseNumber(position.lastPrice);

    const normalizedAvg =
      normalizePriceByTick(avgCost, position.symbol, {
        reference: markPriceCandidate ?? undefined
      }) ?? avgCost;

    const normalizedMark =
      normalizePriceByTick(markPriceCandidate, position.symbol, {
        reference: normalizedAvg || undefined
      }) ?? markPriceCandidate ?? null;

    const unrealized =
      parseNumber(position.unrealized_pnl) ?? parseNumber(position.unrealizedPnL);

    const markPrice = normalizedMark;
    const effectiveAvg = normalizedAvg;
    const pnl = unrealized ??
      (markPrice != null
        ? (markPrice - effectiveAvg) * quantity * (direction === 'long' ? 1 : -1)
        : 0);

    return {
      id: position.contract_id?.toString() ?? `${position.account}:${position.symbol ?? 'UNKNOWN'}`,
      symbol: position.symbol ?? '—',
      direction,
      quantity,
      avgPrice: effectiveAvg,
      markPrice,
      pnl
    };
  });
};

export const fetchAccountSummary = async (
  token: string,
  { refresh = false }: { refresh?: boolean } = {}
): Promise<AccountSummaryPayload> => {
  const searchParams = new URLSearchParams();
  if (refresh) {
    searchParams.set('refresh', 'true');
  }
  const query = searchParams.toString();
  const endpoint = query ? `/account/summary?${query}` : '/account/summary';
  return fetchJson<AccountSummaryPayload>(endpoint, token, { method: 'GET' });
};

export const fetchAccountPositions = async (
  token: string,
  { refresh = false }: { refresh?: boolean } = {}
): Promise<AccountPositionsPayload> => {
  const searchParams = new URLSearchParams();
  if (refresh) {
    searchParams.set('refresh', 'true');
  }
  const query = searchParams.toString();
  const endpoint = query ? `/account/positions?${query}` : '/account/positions';
  return fetchJson<AccountPositionsPayload>(endpoint, token, { method: 'GET' });
};

export const subscribeAccount = async (token: string): Promise<void> => {
  await fetchJson<Record<string, unknown>>('/account/subscribe', token, { method: 'POST' });
};

export const unsubscribeAccount = async (token: string): Promise<void> => {
  await fetchJson<Record<string, unknown>>('/account/unsubscribe', token, { method: 'POST' });
};
