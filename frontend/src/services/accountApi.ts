import type { AccountSummary, PositionItem } from '@features/dashboard/types';
import { resolveApiUrl } from './config.js';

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
  }>;
  count: number;
}

export class AccountApiError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'AccountApiError';
  }
}

const fetchJson = async <T>(url: string, token: string, init?: RequestInit): Promise<T> => {
  const headers: HeadersInit = {
    Accept: 'application/json',
    ...(init?.headers ?? {}),
    Authorization: `Bearer ${token}`
  };
  if (init?.body && !(headers as Record<string, string>)['Content-Type']) {
    (headers as Record<string, string>)['Content-Type'] = 'application/json';
  }

  const response = await fetch(url, {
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
  const daily = metric(metrics, ['DailyPnL', 'RealizedPnL']);

  return {
    accountId: payload.account,
    currency: payload.currency,
    balance,
    equity,
    available,
    marginUsed,
    pnlDaily: daily,
    pnlTotal: realized + unrealized,
    updatedAt: payload.updated_at
  };
};

export const mapAccountPositions = (payload: AccountPositionsPayload): PositionItem[] => {
  return payload.positions.map((position) => {
    const size = Number(position.position ?? 0);
    const avgCost = Number(position.avg_cost ?? 0);
    const direction = size >= 0 ? 'long' : 'short';
    const quantity = Math.abs(size);

    return {
      id: position.contract_id?.toString() ?? `${position.account}:${position.symbol ?? 'UNKNOWN'}`,
      symbol: position.symbol ?? '—',
      direction,
      quantity,
      avgPrice: Number.isFinite(avgCost) ? avgCost : 0,
      markPrice: Number.isFinite(avgCost) ? avgCost : 0,
      pnl: 0
    };
  });
};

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

export const fetchAccountSummary = async (
  token: string,
  { refresh = false }: { refresh?: boolean } = {}
): Promise<AccountSummaryPayload> => {
  const url = new URL(absoluteUrl('/api/account/summary'));
  if (refresh) {
    url.searchParams.set('refresh', 'true');
  }
  return fetchJson<AccountSummaryPayload>(url.toString(), token, { method: 'GET' });
};

export const fetchAccountPositions = async (
  token: string,
  { refresh = false }: { refresh?: boolean } = {}
): Promise<AccountPositionsPayload> => {
  const url = new URL(absoluteUrl('/api/account/positions'));
  if (refresh) {
    url.searchParams.set('refresh', 'true');
  }
  return fetchJson<AccountPositionsPayload>(url.toString(), token, { method: 'GET' });
};

export const subscribeAccount = async (token: string): Promise<void> => {
  const url = absoluteUrl('/api/account/subscribe');
  await fetchJson<Record<string, unknown>>(url, token, { method: 'POST' });
};

export const unsubscribeAccount = async (token: string): Promise<void> => {
  const url = absoluteUrl('/api/account/unsubscribe');
  await fetchJson<Record<string, unknown>>(url, token, { method: 'POST' });
};
