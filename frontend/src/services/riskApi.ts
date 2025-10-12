import type { RiskRuleItem } from '@features/dashboard/types';
import type {
  RiskEventItem,
  RiskRuleMetrics,
  RiskMetricsSummary
} from '@features/risk/types';
import { resolveApiUrl } from './config.js';

export interface RiskRulePayload {
  rule_id: string;
  symbol?: string | null;
  enabled: boolean;
  position_limit?: {
    max_net?: number | null;
    max_long?: number | null;
    max_short?: number | null;
  } | null;
  loss_limit?: {
    max_unrealized?: number | null;
    max_unrealized_pct?: number | null;
  } | null;
  stop_loss_offset?: number | null;
  take_profit_offset?: number | null;
  trailing_stop?: {
    price_distance?: number | null;
    percent?: number | null;
  } | null;
  notes?: string | null;
}

export interface RiskRuleListResponse {
  items: RiskRulePayload[];
}

export interface RiskEventPayload {
  rule_id: string;
  symbol: string;
  message: string;
  level: string;
  created_at: string;
  metrics?: Record<string, number> | null;
  actions?: Array<{
    action: string;
    symbol: string;
    side?: string | null;
    quantity?: number | null;
    description?: string | null;
  }> | null;
}

export interface RiskEventsResponse {
  items: RiskEventPayload[];
}

export interface RiskRuleMetricsPayload {
  events: number;
  last_event_at?: string | null;
  levels?: Record<string, number>;
  actions?: Record<string, number>;
  metrics?: Record<string, number>;
}

export interface RiskMetricsPayload {
  total_events: number;
  events_by_level: Record<string, number>;
  actions: Record<string, number>;
  last_event_at?: string | null;
  tracked_metrics: Record<string, number>;
  rules: Record<string, RiskRuleMetricsPayload>;
}

export class RiskApiError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'RiskApiError';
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

const fetchJson = async <T>(
  path: string,
  token: string,
  options: RequestInit = {}
): Promise<T> => {
  const url = absoluteUrl(path);
  const headers: HeadersInit = {
    Accept: 'application/json',
    Authorization: `Bearer ${token}`,
    ...(options.headers ?? {})
  };
  if (options.body && !(headers as Record<string, string>)['Content-Type']) {
    (headers as Record<string, string>)['Content-Type'] = 'application/json';
  }

  const response = await fetch(url, {
    ...options,
    headers
  });

  if (response.status === 401) {
    throw new RiskApiError('风控接口认证失败');
  }
  if (!response.ok) {
    throw new RiskApiError(`请求风控接口失败 (${response.status})`);
  }

  const text = await response.text();
  if (!text) {
    return JSON.parse('{}') as T;
  }

  try {
    return JSON.parse(text) as T;
  } catch (error) {
    throw new RiskApiError('解析风控接口响应失败');
  }
};

const toRuleMetrics = (payload?: RiskRuleMetricsPayload): RiskRuleMetrics | null => {
  if (!payload) {
    return null;
  }
  return {
    events: payload.events ?? 0,
    lastEventAt: payload.last_event_at ?? null,
    levels: payload.levels ?? {},
    actions: payload.actions ?? {},
    metrics: payload.metrics ?? {}
  };
};

export const mapRiskRule = (
  payload: RiskRulePayload,
  metricsMap: Record<string, RiskRuleMetricsPayload> | undefined
): RiskRuleItem => {
  const trailing = payload.trailing_stop ?? null;
  const metrics = toRuleMetrics(metricsMap?.[payload.rule_id]);
  return {
    id: payload.rule_id,
    symbol: payload.symbol ?? null,
    type: trailing ? 'trailing' : 'fixed',
    enabled: payload.enabled,
    stopLossOffset: payload.stop_loss_offset ?? null,
    takeProfitOffset: payload.take_profit_offset ?? null,
    trailingDistance: trailing?.price_distance ?? null,
    trailingPercent: trailing?.percent ?? null,
    positionLimit: payload.position_limit
      ? {
          maxNet: payload.position_limit.max_net ?? null,
          maxLong: payload.position_limit.max_long ?? null,
          maxShort: payload.position_limit.max_short ?? null
        }
      : null,
    lossLimit: payload.loss_limit
      ? {
          maxUnrealized: payload.loss_limit.max_unrealized ?? null,
          maxUnrealizedPct: payload.loss_limit.max_unrealized_pct ?? null
        }
      : null,
    notes: payload.notes ?? null,
    metrics
  };
};

export const mapRiskRules = (
  items: RiskRulePayload[],
  metricsMap: Record<string, RiskRuleMetricsPayload> | undefined
): RiskRuleItem[] => {
  return items.map((item) => mapRiskRule(item, metricsMap));
};

const normalizeEvent = (payload: RiskEventPayload): RiskEventItem => {
  return {
    id: `${payload.rule_id}:${payload.created_at}`,
    ruleId: payload.rule_id,
    symbol: payload.symbol,
    level: payload.level,
    message: payload.message,
    createdAt: payload.created_at,
    metrics: payload.metrics ?? null,
    actions: Array.isArray(payload.actions)
      ? payload.actions.map((action) => ({
          action: action.action,
          symbol: action.symbol,
          side: action.side ?? null,
          quantity: action.quantity ?? null,
          description: action.description ?? null
        }))
      : []
  };
};

export const mapRiskEvents = (items: RiskEventPayload[]): RiskEventItem[] => {
  return items
    .map(normalizeEvent)
    .sort((a, b) => new Date(b.createdAt).getTime() - new Date(a.createdAt).getTime());
};

export const mapRiskMetrics = (payload: RiskMetricsPayload): RiskMetricsSummary => {
  const rules: Record<string, RiskRuleMetrics> = {};
  for (const [ruleId, metrics] of Object.entries(payload.rules ?? {})) {
    rules[ruleId] = toRuleMetrics(metrics) ?? {
      events: 0,
      lastEventAt: null,
      levels: {},
      actions: {},
      metrics: {}
    };
  }
  return {
    totalEvents: payload.total_events ?? 0,
    eventsByLevel: payload.events_by_level ?? {},
    actions: payload.actions ?? {},
    lastEventAt: payload.last_event_at ?? null,
    trackedMetrics: payload.tracked_metrics ?? {},
    rules
  };
};

export const fetchRiskRules = async (token: string): Promise<RiskRuleListResponse> => {
  return fetchJson<RiskRuleListResponse>('/api/risk/rules', token, { method: 'GET' });
};

export const fetchRiskMetrics = async (token: string): Promise<RiskMetricsPayload> => {
  return fetchJson<RiskMetricsPayload>('/api/risk/metrics', token, { method: 'GET' });
};

export const fetchRiskEvents = async (
  token: string,
  { limit = 20 }: { limit?: number } = {}
): Promise<RiskEventsResponse> => {
  const url = new URL(absoluteUrl('/api/risk/events'));
  if (limit) {
    url.searchParams.set('limit', limit.toString());
  }
  return fetchJson<RiskEventsResponse>(url.toString(), token, { method: 'GET' });
};
