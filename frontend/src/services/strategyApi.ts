import type {
  StrategyFileItem,
  StrategyItem,
  StrategyMetricsSnapshot,
  StrategyOrderItem,
  StrategyPerformanceSnapshot,
  StrategyParameterConfig,
  StrategyScheduleConfig,
  StrategyScheduleWindow,
  StrategyTemplateItem
} from '@features/dashboard/types';
import { resolveRequestUrl } from './config.js';

export interface StrategyTemplatePayload {
  identifier: string;
  name: string;
  description?: string | null;
  parameters?: Record<string, Record<string, unknown>> | null;
}

export interface StrategyFilePayload {
  path: string;
  name: string;
  module: string;
  metadata?: StrategyFileMetadataPayload | null;
}

export interface StrategyFileMetadataPayload {
  class_name?: string | null;
  qualified_name?: string | null;
  base_class?: string | null;
  base_class_path?: string | null;
  strategy_type?: string | null;
  strategy_name?: string | null;
  file_path?: string | null;
  description?: string | null;
  parameters?: StrategyParameterConfig[] | null;
  schedule?: {
    skip_weekends?: boolean | null;
    windows?: StrategyScheduleWindow[] | null;
  } | null;
  summary_points?: string[] | null;
}

export interface StrategyMutationPayload {
  name: string;
  symbol: string;
  mode: StrategyItem['mode'];
  templateId?: string | null;
  description?: string | null;
  skipWeekends?: boolean;
  windows?: StrategyScheduleWindow[] | null;
  parameters?: StrategyParameterConfig[] | null;
  enabled?: boolean;
  active?: boolean;
  tags?: string[] | null;
}

export interface StrategyTemplateListResponse {
  templates: StrategyTemplatePayload[];
}

export interface StrategyFileListResponse {
  files: StrategyFilePayload[];
}

export interface StrategyRecordPayload {
  name: string;
  title?: string | null;
  description?: string | null;
  enabled: boolean;
  active: boolean;
  skip_weekends?: boolean | null;
  windows?: Array<Record<string, unknown>> | null;
  parameters?: Array<Record<string, unknown>> | null;
  state?: string | null;
  mode?: string | null;
  strategy_type?: string | null;
  template?: string | null;
  last_signal?: string | null;
  symbol?: string | null;
  instrument?: string | null;
  tags?: string[] | null;
  updated_at?: string | null;
  metrics?: Record<string, unknown> | null;
  metrics_updated_at?: string | null;
}

export interface StrategyListResponse {
  strategies: StrategyRecordPayload[];
}

export interface StrategyOrderPayload {
  order_id?: string | null;
  strategy_id?: string | null;
  timestamp?: string | null;
  quantity?: number | string | null;
  price?: number | string | null;
  side?: string | null;
  pnl?: number | string | null;
  [key: string]: unknown;
}

export interface StrategyPerformanceResponse {
  summary?: Record<string, unknown> | null;
  orders?: {
    items?: StrategyOrderPayload[] | null;
    total?: number | null;
    page?: number | null;
    page_size?: number | null;
    has_next?: boolean | null;
  } | null;
  realtime?: Record<string, unknown> | null;
  updated_at?: string | null;
}

export interface StrategyMetricsResponse {
  metrics?: Record<string, unknown> | null;
  period?: string | null;
  updated_at?: string | null;
}

export interface StrategyPerformanceParams {
  strategyId: string;
  period?: string;
  page?: number;
  pageSize?: number;
}

export interface StrategyMetricsParams {
  strategyId: string;
}

export interface StrategyStartParams {
  strategyId: string;
  ignoreSchedule?: boolean;
}

export interface StrategyStopParams {
  strategyId: string;
}

export class StrategyApiError extends Error {
  constructor(message: string, public readonly status?: number) {
    super(message);
    this.name = 'StrategyApiError';
  }
}

const requestJson = async <T>(
  path: string,
  token: string,
  init: RequestInit = {}
): Promise<T> => {
  const url = resolveRequestUrl(path);
  const headers: HeadersInit = {
    Accept: 'application/json',
    Authorization: `Bearer ${token}`,
    ...(init.headers ?? {})
  };
  if (init.body && !(headers as Record<string, string>)['Content-Type']) {
    (headers as Record<string, string>)['Content-Type'] = 'application/json';
  }

  const response = await fetch(url, { ...init, headers });

  if (response.status === 401) {
    throw new StrategyApiError('认证状态已失效，请重新登录', response.status);
  }
  if (!response.ok) {
    let detail = '调用策略服务失败';
    try {
      const payload = await response.json();
      if (payload && typeof payload === 'object' && typeof payload.detail === 'string') {
        detail = payload.detail;
      }
    } catch (error) {
      // ignore parsing errors, keep default detail
    }
    throw new StrategyApiError(detail, response.status);
  }

  const text = await response.text();
  if (!text) {
    return JSON.parse('{}') as T;
  }

  try {
    return JSON.parse(text) as T;
  } catch (error) {
    throw new StrategyApiError('解析策略服务响应失败', response.status);
  }
};

const toStrategySchedule = (payload?: StrategyRecordPayload): StrategyScheduleConfig | null => {
  if (!payload) {
    return null;
  }
  const skipWeekends = payload.skip_weekends ?? true;
  const windowsPayload = Array.isArray(payload.windows) ? payload.windows : [];
  const windows: StrategyScheduleWindow[] = windowsPayload
    .map((entry) => {
      const startRaw = entry?.start ?? entry?.begin ?? entry?.from;
      const endRaw = entry?.end ?? entry?.finish ?? entry?.to;
      if (!startRaw || !endRaw) {
        return null;
      }
      const start = typeof startRaw === 'string' ? startRaw : String(startRaw);
      const end = typeof endRaw === 'string' ? endRaw : String(endRaw);
      return { start, end };
    })
    .filter((window): window is StrategyScheduleWindow => Boolean(window));

  return {
    skipWeekends,
    windows,
    timezone: null
  };
};

const toParameterOptions = (value: unknown): StrategyParameterConfig['options'] => {
  if (!Array.isArray(value)) {
    return null;
  }
  return value
    .map((entry) => {
      if (entry && typeof entry === 'object') {
        const option = entry as Record<string, unknown>;
        const optionValue = option.value ?? option.key ?? option.id;
        const label = option.label ?? option.name ?? optionValue;
        if (optionValue === undefined || optionValue === null) {
          return null;
        }
        const normalizedValue =
          typeof optionValue === 'string' || typeof optionValue === 'number' || typeof optionValue === 'boolean'
            ? optionValue
            : String(optionValue);
        return {
          value: normalizedValue,
          label: typeof label === 'string' ? label : String(label)
        };
      }
      if (
        typeof entry === 'string' ||
        typeof entry === 'number' ||
        typeof entry === 'boolean'
      ) {
        return { value: entry, label: String(entry) };
      }
      return null;
    })
    .filter((option): option is { value: string | number | boolean; label: string } => Boolean(option));
};

const toNumber = (value: unknown): number | null => {
  if (typeof value === 'number' && Number.isFinite(value)) {
    return value;
  }
  if (typeof value === 'string') {
    const parsed = Number(value);
    if (Number.isFinite(parsed)) {
      return parsed;
    }
  }
  return null;
};

const mapParameter = (payload: Record<string, unknown>): StrategyParameterConfig => {
  const nameRaw = payload.name ?? payload.key ?? payload.id ?? 'parameter';
  const name = typeof nameRaw === 'string' ? nameRaw : String(nameRaw);
  const labelRaw = payload.label ?? payload.title ?? name;
  const typeRaw = payload.type ?? payload.field_type ?? null;
  const descriptionRaw = payload.description ?? payload.help ?? null;
  const defaultRaw = payload.default ?? payload.default_value ?? payload.initial ?? null;
  const minRaw = payload.min ?? payload.min_value ?? null;
  const maxRaw = payload.max ?? payload.max_value ?? null;
  const stepRaw = payload.step ?? payload.step_value ?? null;

  return {
    name,
    label: typeof labelRaw === 'string' ? labelRaw : String(labelRaw ?? name),
    type: typeof typeRaw === 'string' ? typeRaw : null,
    value: payload.value ?? payload.current ?? null,
    defaultValue: defaultRaw ?? null,
    description: typeof descriptionRaw === 'string' ? descriptionRaw : null,
    options: toParameterOptions(payload.options ?? payload.choices),
    min: toNumber(minRaw),
    max: toNumber(maxRaw),
    step: toNumber(stepRaw)
  };
};

const extractSymbol = (payload: StrategyRecordPayload): string => {
  const symbolFields = [payload.symbol, payload.instrument];
  for (const raw of symbolFields) {
    if (typeof raw === 'string' && raw.trim()) {
      return raw;
    }
  }
  const parameters = Array.isArray(payload.parameters) ? payload.parameters : [];
  for (const entry of parameters) {
    if (!entry) {
      continue;
    }
    const candidateName = (entry.name ?? entry.key ?? entry.id ?? '') as string;
    if (!candidateName) {
      continue;
    }
    const normalizedName = candidateName.toLowerCase();
    if (['symbol', 'instrument', 'ticker'].includes(normalizedName)) {
      const value = entry.value ?? entry.default ?? entry.current;
      if (typeof value === 'string' && value.trim()) {
        return value;
      }
      if (Array.isArray(value)) {
        return value.filter((item) => typeof item === 'string').join(', ');
      }
    }
  }
  return '--';
};

const toStrategyMode = (payload: StrategyRecordPayload): StrategyItem['mode'] => {
  const modeCandidates = [payload.mode, payload.state, payload.strategy_type];
  for (const raw of modeCandidates) {
    if (typeof raw !== 'string') {
      continue;
    }
    const value = raw.toLowerCase();
    if (value.includes('live')) {
      return 'live';
    }
    if (value.includes('paper') || value.includes('sim')) {
      return 'paper';
    }
    if (value.includes('backtest') || value.includes('bt')) {
      return 'backtest';
    }
  }

  const parameters = Array.isArray(payload.parameters) ? payload.parameters : [];
  const modeParam = parameters.find((entry) => {
    const name = typeof entry?.name === 'string' ? entry.name.toLowerCase() : '';
    return ['mode', 'account_mode', 'run_mode'].includes(name);
  });
  if (modeParam) {
    const value = modeParam.value ?? modeParam.default ?? modeParam.current;
    if (typeof value === 'string') {
      const normalized = value.toLowerCase();
      if (normalized.includes('live')) {
        return 'live';
      }
      if (normalized.includes('paper') || normalized.includes('sim')) {
        return 'paper';
      }
      if (normalized.includes('backtest') || normalized.includes('bt')) {
        return 'backtest';
      }
    }
  }

  return 'paper';
};

const toStrategyStatus = (payload: StrategyRecordPayload): StrategyItem['status'] => {
  const stateRaw = payload.state ?? null;
  if (typeof stateRaw === 'string') {
    const normalized = stateRaw.toLowerCase();
    if (['error', 'failed', 'crashed'].includes(normalized)) {
      return 'error';
    }
    if (['running', 'active', 'live'].includes(normalized)) {
      return 'running';
    }
    if (['starting', 'initializing', 'initialising', 'pending'].includes(normalized)) {
      return 'starting';
    }
    if (['stopped', 'idle', 'disabled', 'inactive'].includes(normalized)) {
      return 'stopped';
    }
  }
  if (payload.active) {
    return 'running';
  }
  if (payload.enabled) {
    return 'starting';
  }
  return 'stopped';
};

const toReturnRate = (payload: StrategyRecordPayload): number => {
  const rawReturn =
    (payload as { return_rate?: unknown }).return_rate ??
    (payload as { returnRate?: unknown }).returnRate;
  const direct = toNumber(rawReturn);
  if (direct !== null) {
    return direct;
  }
  const metrics = payload.metrics;
  if (metrics && typeof metrics === 'object') {
    const metricReturn =
      toNumber(metrics.return_rate) ??
      toNumber(metrics.annualized_return) ??
      toNumber(metrics.pnl) ??
      null;
    if (metricReturn !== null) {
      return metricReturn;
    }
  }
  return 0;
};

const mapMetricsSnapshot = (
  payload: StrategyRecordPayload | StrategyMetricsResponse,
  fallbackPeriod?: string | null
): StrategyMetricsSnapshot | null => {
  const metrics = (payload as StrategyMetricsResponse).metrics ?? (payload as StrategyRecordPayload).metrics;
  if (!metrics || typeof metrics !== 'object') {
    return null;
  }
  const normalized: Record<string, number | string> = {};
  for (const [key, value] of Object.entries(metrics)) {
    if (typeof value === 'number') {
      normalized[key] = value;
      continue;
    }
    if (typeof value === 'string') {
      const parsed = Number(value);
      normalized[key] = Number.isFinite(parsed) ? parsed : value;
      continue;
    }
    if (value === null || value === undefined) {
      continue;
    }
    normalized[key] = String(value);
  }
  const updatedAt =
    (payload as StrategyMetricsResponse).updated_at ??
    (payload as StrategyRecordPayload).metrics_updated_at ??
    null;
  const period = (payload as StrategyMetricsResponse).period ?? fallbackPeriod ?? null;
  return {
    metrics: normalized,
    updatedAt: typeof updatedAt === 'string' ? updatedAt : null,
    period
  };
};

const mapOrderItem = (payload: StrategyOrderPayload, index: number, strategyId: string): StrategyOrderItem => {
  const orderId = payload.order_id ?? payload.id ?? `${strategyId}-${index}`;
  const timestampRaw = payload.timestamp ?? payload.created_at ?? null;
  const quantity = toNumber(payload.quantity) ?? 0;
  const price = toNumber(payload.price ?? payload.last_price) ?? 0;
  const pnl = toNumber(payload.pnl ?? payload.realized_pnl ?? payload.unrealized_pnl);
  const metadata: Record<string, unknown> | null = {};
  for (const [key, value] of Object.entries(payload)) {
    if (['order_id', 'id', 'timestamp', 'created_at', 'quantity', 'price', 'side', 'pnl', 'strategy_id'].includes(key)) {
      continue;
    }
    metadata[key] = value;
  }
  return {
    id: typeof orderId === 'string' ? orderId : `${strategyId}-${index}`,
    timestamp: typeof timestampRaw === 'string' ? timestampRaw : new Date().toISOString(),
    side: typeof payload.side === 'string' ? payload.side : 'UNKNOWN',
    quantity,
    price,
    pnl: pnl ?? null,
    metadata: Object.keys(metadata).length > 0 ? metadata : null
  };
};

const mapPerformanceSummary = (
  payload?: Record<string, unknown> | null
): Record<string, number | string | null> => {
  if (!payload || typeof payload !== 'object') {
    return {};
  }
  const summary: Record<string, number | string | null> = {};
  for (const [key, value] of Object.entries(payload)) {
    if (typeof value === 'number') {
      summary[key] = value;
      continue;
    }
    if (typeof value === 'string') {
      const parsed = Number(value);
      summary[key] = Number.isFinite(parsed) ? parsed : value;
      continue;
    }
    if (value === null || value === undefined) {
      summary[key] = null;
      continue;
    }
    summary[key] = String(value);
  }
  return summary;
};

export const mapStrategyRecord = (payload: StrategyRecordPayload): StrategyItem => {
  const schedule = toStrategySchedule(payload);
  const parameters = Array.isArray(payload.parameters)
    ? payload.parameters.map((entry) => mapParameter(entry as Record<string, unknown>))
    : null;
  const metricsSnapshot = mapMetricsSnapshot(payload);

  return {
    id: payload.name,
    name: (payload.title ?? payload.name) ?? payload.name,
    symbol: extractSymbol(payload),
    status: toStrategyStatus(payload),
    mode: toStrategyMode(payload),
    returnRate: toReturnRate(payload),
    lastSignal: typeof payload.last_signal === 'string' ? payload.last_signal : null,
    description: typeof payload.description === 'string' ? payload.description : null,
    templateId: payload.strategy_type ?? payload.template ?? null,
    schedule,
    parameters,
    metricsSnapshot,
    performanceSnapshot: null,
    lastUpdatedAt: typeof payload.updated_at === 'string' ? payload.updated_at : null,
    enabled: typeof payload.enabled === 'boolean' ? payload.enabled : undefined,
    active: typeof payload.active === 'boolean' ? payload.active : undefined,
    tags: Array.isArray(payload.tags)
      ? payload.tags.filter((tag): tag is string => typeof tag === 'string')
      : null
  };
};

export const mapStrategyRecords = (payloads: StrategyRecordPayload[]): StrategyItem[] => {
  return payloads.map((payload) => mapStrategyRecord(payload));
};

const mapStrategyTemplate = (payload: StrategyTemplatePayload): StrategyTemplateItem => {
  const parametersSource = payload.parameters ?? null;
  const parameterEntries = parametersSource ? Object.values(parametersSource) : [];
  const parameters = parameterEntries
    .map((entry) => (entry ? mapParameter(entry as Record<string, unknown>) : null))
    .filter((value): value is StrategyParameterConfig => Boolean(value));
  return {
    id: payload.identifier,
    name: payload.name ?? payload.identifier,
    description: typeof payload.description === 'string' ? payload.description : null,
    parameters: parameters.length ? parameters : null
  };
};

const mapStrategyFileMetadata = (
  metadata: StrategyFileMetadataPayload | null | undefined
): StrategyFileItem['metadata'] => {
  if (!metadata) {
    return null;
  }
  const schedulePayload = metadata.schedule ?? null;
  const windows = Array.isArray(schedulePayload?.windows)
    ? schedulePayload!.windows!
        .map((window) => {
          if (!window) {
            return null;
          }
          const startRaw = window.start ?? null;
          const endRaw = window.end ?? null;
          const start = typeof startRaw === 'string' ? startRaw : startRaw != null ? String(startRaw) : '';
          const end = typeof endRaw === 'string' ? endRaw : endRaw != null ? String(endRaw) : '';
          if (!start || !end) {
            return null;
          }
          return { start, end } as StrategyScheduleWindow;
        })
        .filter((entry): entry is StrategyScheduleWindow => Boolean(entry))
    : null;

  return {
    className: metadata.class_name ?? null,
    qualifiedName: metadata.qualified_name ?? null,
    baseClass: metadata.base_class ?? null,
    baseClassPath: metadata.base_class_path ?? null,
    strategyType: metadata.strategy_type ?? null,
    strategyName: metadata.strategy_name ?? null,
    filePath: metadata.file_path ?? null,
    description: metadata.description ?? null,
    parameters: metadata.parameters ?? null,
    schedule: schedulePayload
      ? {
          skipWeekends:
            typeof schedulePayload.skip_weekends === 'boolean'
              ? schedulePayload.skip_weekends
              : schedulePayload.skip_weekends == null
                ? null
                : Boolean(schedulePayload.skip_weekends),
          windows
        }
      : null,
    summaryPoints: metadata.summary_points ?? null
  };
};

const mapStrategyFile = (payload: StrategyFilePayload): StrategyFileItem => ({
  path: payload.path,
  name: payload.name,
  module: payload.module,
  metadata: mapStrategyFileMetadata(payload.metadata ?? null)
});

export const mapStrategyPerformance = (
  strategyId: string,
  payload: StrategyPerformanceResponse,
  period: string
): StrategyPerformanceSnapshot => {
  const items = Array.isArray(payload.orders?.items) ? payload.orders?.items : [];
  const orders: StrategyOrderItem[] = items.map((item, index) =>
    mapOrderItem(item ?? {}, index, strategyId)
  );
  const summary = mapPerformanceSummary(payload.summary ?? null);
  const realtime = payload.realtime ? mapPerformanceSummary(payload.realtime) : null;
  return {
    summary,
    orders,
    totalOrders: payload.orders?.total ?? orders.length,
    page: payload.orders?.page ?? 1,
    pageSize: payload.orders?.page_size ?? orders.length,
    hasNext: Boolean(payload.orders?.has_next),
    realtime,
    updatedAt: payload.updated_at ?? null,
    period
  };
};

export const mapStrategyMetrics = (
  payload: StrategyMetricsResponse,
  period?: string
): StrategyMetricsSnapshot | null => {
  return mapMetricsSnapshot(payload, period ?? payload.period ?? null);
};

export const fetchStrategyTemplates = async (
  token: string
): Promise<StrategyTemplateListResponse> => {
  return requestJson<StrategyTemplateListResponse>('/strategy/templates', token);
};

export const fetchStrategyFiles = async (
  token: string
): Promise<StrategyFileListResponse> => {
  return requestJson<StrategyFileListResponse>('/strategy/files', token);
};

export const fetchStrategies = async (token: string): Promise<StrategyListResponse> => {
  return requestJson<StrategyListResponse>('/strategy', token);
};

export const fetchStrategyPerformance = async (
  token: string,
  params: StrategyPerformanceParams
): Promise<StrategyPerformanceResponse> => {
  const searchParams = new URLSearchParams();
  searchParams.set('period', params.period ?? 'day');
  searchParams.set('page', String(params.page ?? 1));
  searchParams.set('page_size', String(params.pageSize ?? 50));
  const query = searchParams.toString();
  const endpoint = `/strategy/${params.strategyId}/performance${query ? `?${query}` : ''}`;
  return requestJson<StrategyPerformanceResponse>(endpoint, token);
};

export const fetchStrategyMetrics = async (
  token: string,
  params: StrategyMetricsParams
): Promise<StrategyMetricsResponse> => {
  return requestJson<StrategyMetricsResponse>(`/strategy/${params.strategyId}/metrics`, token);
};

const normalizeParameterValue = (value: unknown): unknown => {
  if (typeof value === 'string') {
    const trimmed = value.trim();
    if (!trimmed.length) {
      return null;
    }
    if (trimmed === 'true' || trimmed === 'false') {
      return trimmed === 'true';
    }
    const parsed = Number(trimmed);
    if (!Number.isNaN(parsed)) {
      return parsed;
    }
    return trimmed;
  }
  return value ?? null;
};

const toParameterRequest = (parameter: StrategyParameterConfig): Record<string, unknown> => {
  const payload: Record<string, unknown> = {
    name: parameter.name,
    label: parameter.label ?? parameter.name,
    type: parameter.type ?? null,
    value: normalizeParameterValue(parameter.value),
    description: parameter.description ?? null
  };
  if (parameter.options?.length) {
    payload.options = parameter.options.map((option) => ({
      value: option.value,
      label: option.label
    }));
  }
  if (typeof parameter.min === 'number') {
    payload.min = parameter.min;
  }
  if (typeof parameter.max === 'number') {
    payload.max = parameter.max;
  }
  if (typeof parameter.step === 'number') {
    payload.step = parameter.step;
  }
  if (parameter.defaultValue !== undefined) {
    payload.default = parameter.defaultValue;
  }
  return payload;
};

const toParameterOverrides = (
  parameters: StrategyParameterConfig[] | null | undefined
): Record<string, unknown> => {
  if (!parameters?.length) {
    return {};
  }

  return parameters.reduce<Record<string, unknown>>((accumulator, parameter) => {
    const key = parameter.name?.trim();
    if (!key) {
      return accumulator;
    }
    accumulator[key] = parameter.value ?? parameter.defaultValue ?? null;
    return accumulator;
  }, {});
};

const toSchedulePayload = (
  payload: StrategyMutationPayload
): { skip_weekends: boolean; windows: StrategyScheduleWindow[] } => {
  const windows = (payload.windows ?? [])
    .filter((window) => Boolean(window.start) && Boolean(window.end))
    .map((window) => ({ start: window.start, end: window.end }));

  return {
    skip_weekends: payload.skipWeekends ?? true,
    windows
  };
};

const toStrategyMutationBody = (payload: StrategyMutationPayload): Record<string, unknown> => {
  const strategyId = payload.name.trim();
  const templateId = payload.templateId ?? null;
  const schedule = toSchedulePayload(payload);
  const parameters = toParameterOverrides(payload.parameters);

  const body: Record<string, unknown> = {
    strategy_id: strategyId,
    strategy_type: templateId,
    title: payload.name,
    description: payload.description ?? null,
    enabled: payload.enabled ?? true,
    parameters,
    schedule,
    auto_start: payload.active ?? false,
    ignore_schedule: false,
    // Backwards compatible fields retained for downstream consumers relying on the legacy shape.
    name: payload.name,
    symbol: payload.symbol,
    instrument: payload.symbol,
    mode: payload.mode,
    template: templateId,
    active: payload.active ?? false,
    skip_weekends: schedule.skip_weekends,
    windows: schedule.windows,
    parameters_legacy: payload.parameters?.map((parameter) => toParameterRequest(parameter)) ?? []
  };

  if (payload.tags && payload.tags.length) {
    body.tags = payload.tags;
  }

  return body;
};

export const startStrategyRequest = async (
  token: string,
  params: StrategyStartParams
): Promise<StrategyRecordPayload> => {
  const searchParams = new URLSearchParams();
  if (params.ignoreSchedule) {
    searchParams.set('ignore_schedule', 'true');
  }
  const query = searchParams.toString();
  const endpoint = `/strategy/${params.strategyId}/start${query ? `?${query}` : ''}`;
  const response = await requestJson<{ strategy: StrategyRecordPayload }>(endpoint, token, {
    method: 'POST'
  });
  return response.strategy;
};

export const stopStrategyRequest = async (
  token: string,
  params: StrategyStopParams
): Promise<StrategyRecordPayload> => {
  const response = await requestJson<{ strategy: StrategyRecordPayload }>(
    `/strategy/${params.strategyId}/stop`,
    token,
    { method: 'POST' }
  );
  return response.strategy;
};

export const listStrategiesMapped = async (token: string): Promise<StrategyItem[]> => {
  const response = await fetchStrategies(token);
  return mapStrategyRecords(response.strategies ?? []);
};

export const listStrategyTemplatesMapped = async (token: string): Promise<StrategyTemplateItem[]> => {
  const response = await fetchStrategyTemplates(token);
  return (response.templates ?? []).map((template) => mapStrategyTemplate(template));
};

export const listStrategyFilesMapped = async (token: string): Promise<StrategyFileItem[]> => {
  const response = await fetchStrategyFiles(token);
  return (response.files ?? []).map((file) => mapStrategyFile(file));
};

export const getStrategyPerformanceSnapshot = async (
  token: string,
  params: StrategyPerformanceParams
): Promise<{ performance: StrategyPerformanceSnapshot; metrics: StrategyMetricsSnapshot | null }> => {
  const payload = await fetchStrategyPerformance(token, params);
  const performance = mapStrategyPerformance(params.strategyId, payload, params.period ?? 'day');
  const metrics = payload.realtime
    ? mapStrategyMetrics({
        metrics: payload.realtime,
        period: params.period ?? 'day',
        updated_at: payload.updated_at ?? null
      } as StrategyMetricsResponse)
    : null;
  return { performance, metrics };
};

export const getStrategyMetricsSnapshot = async (
  token: string,
  params: StrategyMetricsParams
): Promise<StrategyMetricsSnapshot | null> => {
  const payload = await fetchStrategyMetrics(token, params);
  return mapStrategyMetrics(payload, payload.period ?? undefined);
};

export const createStrategyRequest = async (
  token: string,
  payload: StrategyMutationPayload
): Promise<StrategyRecordPayload> => {
  const body = toStrategyMutationBody(payload);
  const response = await requestJson<{ strategy: StrategyRecordPayload }>('/strategy', token, {
    method: 'POST',
    body: JSON.stringify(body)
  });
  return response.strategy;
};

export const updateStrategyRequest = async (
  token: string,
  params: { strategyId: string; payload: StrategyMutationPayload }
): Promise<StrategyRecordPayload> => {
  const body = toStrategyMutationBody(params.payload);
  const response = await requestJson<{ strategy: StrategyRecordPayload }>(
    `/strategy/${params.strategyId}`,
    token,
    {
      method: 'PUT',
      body: JSON.stringify(body)
    }
  );
  return response.strategy;
};
