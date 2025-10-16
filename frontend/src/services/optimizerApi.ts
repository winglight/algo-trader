import type {
  OptimizerCombinationResult,
  OptimizerDomCoverageEntry,
  OptimizerJobItem,
  OptimizerJobResultSnapshot,
  OptimizerJobStatus,
  OptimizerParameterSpace,
  OptimizerResultRankings
} from '@features/optimizer/types';
import { resolveRequestUrl } from './config.js';

export interface OptimizerParameterSpacePayload {
  base?: Record<string, unknown> | null;
  features?: Record<string, Record<string, unknown>> | null;
}

export interface OptimizerJobPayload {
  job_id?: string;
  strategy_id?: string;
  objective?: string;
  status?: string;
  progress?: number;
  created_at?: string;
  updated_at?: string;
  metadata?: Record<string, unknown> | null;
  parameter_space?: OptimizerParameterSpacePayload | Record<string, unknown> | null;
  result?: OptimizerJobResultPayload | null;
  error?: string | null;
}

export interface OptimizerJobResultPayload {
  best_parameters?: Record<string, unknown> | null;
  metrics?: Record<string, unknown> | null;
  samples?: number | string | null;
  completed_at?: string | null;
}

export interface OptimizerJobListResponse {
  items?: OptimizerJobPayload[] | null;
}

export interface OptimizerJobResponse {
  job?: OptimizerJobPayload | null;
}

export interface OptimizerJobResultResponsePayload {
  job_id?: string;
  status?: string;
  result?: OptimizerJobResultPayload | null;
  error?: string | null;
}

export interface OptimizerDomCoveragePayload {
  symbol?: string | null;
  status?: string | null;
  samples?: number | string | null;
  start_at?: string | null;
  end_at?: string | null;
  generated_at?: string | null;
}

export interface OptimizerDomCoverageResponse {
  items?: OptimizerDomCoveragePayload[] | null;
}

export interface OptimizerJobSubmissionParams {
  strategyId: string;
  objective?: string;
  parameterSpace: OptimizerParameterSpace;
  metadata?: Record<string, unknown>;
  jobId?: string | null;
}

export interface OptimizerJobResultResponseData {
  jobId: string;
  status: OptimizerJobStatus;
  result: OptimizerJobResultSnapshot | null;
  error?: string | null;
}

export class OptimizerApiError extends Error {
  constructor(message: string, public readonly status?: number) {
    super(message);
    this.name = 'OptimizerApiError';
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
    throw new OptimizerApiError('认证信息无效，请重新登录后再试。', response.status);
  }
  if (!response.ok) {
    let detail = '调用优化器服务失败';
    try {
      const payload = await response.json();
      if (payload && typeof payload === 'object' && typeof payload.detail === 'string') {
        detail = payload.detail;
      }
    } catch (error) {
      // ignore parsing errors, keep default detail
    }
    throw new OptimizerApiError(detail, response.status);
  }

  const text = await response.text();
  if (!text) {
    return JSON.parse('{}') as T;
  }

  try {
    return JSON.parse(text) as T;
  } catch (error) {
    throw new OptimizerApiError('解析优化器服务响应失败', response.status);
  }
};

const toStatus = (value: unknown): OptimizerJobStatus => {
  if (value === 'running') {
    return 'running';
  }
  if (value === 'completed') {
    return 'completed';
  }
  if (value === 'failed') {
    return 'failed';
  }
  return 'pending';
};

const toNumber = (value: unknown, fallback = 0): number => {
  if (typeof value === 'number' && Number.isFinite(value)) {
    return value;
  }
  if (typeof value === 'string') {
    const parsed = Number.parseFloat(value);
    if (Number.isFinite(parsed)) {
      return parsed;
    }
  }
  return fallback;
};

const normalizeRecord = (value: unknown): Record<string, unknown> => {
  if (!value || typeof value !== 'object') {
    return {};
  }
  const record: Record<string, unknown> = {};
  for (const [key, entry] of Object.entries(value as Record<string, unknown>)) {
    record[key] = entry;
  }
  return record;
};

const emptyParameterSpace = (): OptimizerParameterSpace => ({ base: {}, features: {} });

const normalizeArray = (value: unknown): unknown[] => {
  if (Array.isArray(value)) {
    return value;
  }
  if (value === null || value === undefined) {
    return [];
  }
  return [value];
};

const normalizeSpaceObject = (value: unknown): Record<string, unknown[]> => {
  if (!value || typeof value !== 'object') {
    return {};
  }
  const result: Record<string, unknown[]> = {};
  for (const [key, entry] of Object.entries(value as Record<string, unknown>)) {
    result[key] = normalizeArray(entry);
  }
  return result;
};

const normalizeParameterSpacePayload = (value: unknown): OptimizerParameterSpace => {
  if (!value || typeof value !== 'object') {
    return emptyParameterSpace();
  }
  const payload = value as Record<string, unknown>;
  if ('base' in payload || 'features' in payload) {
    const base = normalizeSpaceObject(payload.base);
    const rawFeatures = payload.features;
    const features: Record<string, Record<string, unknown[]>> = {};
    if (rawFeatures && typeof rawFeatures === 'object') {
      for (const [feature, entry] of Object.entries(rawFeatures as Record<string, unknown>)) {
        features[feature] = normalizeSpaceObject(entry);
      }
    }
    return { base, features };
  }
  return { base: normalizeSpaceObject(value), features: {} };
};

const serializeParameterSpace = (
  space: OptimizerParameterSpace
): OptimizerParameterSpacePayload => {
  const base: Record<string, unknown[]> = {};
  for (const [key, values] of Object.entries(space.base)) {
    base[key] = Array.isArray(values) ? [...values] : normalizeArray(values);
  }
  const features: Record<string, Record<string, unknown[]>> = {};
  for (const [feature, entries] of Object.entries(space.features)) {
    const featureSpace: Record<string, unknown[]> = {};
    for (const [key, values] of Object.entries(entries)) {
      featureSpace[key] = Array.isArray(values) ? [...values] : normalizeArray(values);
    }
    features[feature] = featureSpace;
  }
  return { base, features };
};

const mapCombinationEntry = (entry: unknown, fallbackIndex: number): OptimizerCombinationResult | null => {
  if (!entry || typeof entry !== 'object') {
    return null;
  }
  const record = entry as Record<string, unknown>;
  const index = Math.max(1, Math.trunc(toNumber(record.index, fallbackIndex)));
  const featureRaw = record.feature;
  const feature = typeof featureRaw === 'string' && featureRaw.trim() ? featureRaw : null;
  const parameters = normalizeRecord(record.parameters ?? {});
  const metricRecord = normalizeRecord(record.metrics ?? {});
  const sharpeRatio = toNumber(metricRecord.sharpe_ratio ?? metricRecord.sharpeRatio, 0);
  const maxDrawdown = toNumber(metricRecord.max_drawdown ?? metricRecord.maxDrawdown, 0);
  const totalReturn = toNumber(metricRecord.total_return ?? metricRecord.totalReturn, 0);
  const score = toNumber(record.score, 0);
  return {
    index,
    feature,
    parameters,
    metrics: {
      sharpeRatio,
      maxDrawdown,
      totalReturn,
      score
    }
  };
};

const normalizeRankingEntry = (value: unknown): number[] => {
  if (!Array.isArray(value)) {
    return [];
  }
  return value
    .map((item) => Math.max(1, Math.trunc(toNumber(item, 0))))
    .filter((item) => item > 0);
};

const normalizeRankings = (value: unknown): OptimizerResultRankings => {
  if (!value || typeof value !== 'object') {
    return { sharpeRatio: [], totalReturn: [], maxDrawdown: [] };
  }
  const record = value as Record<string, unknown>;
  return {
    sharpeRatio: normalizeRankingEntry(record.sharpe_ratio ?? record.sharpeRatio),
    totalReturn: normalizeRankingEntry(record.total_return ?? record.totalReturn),
    maxDrawdown: normalizeRankingEntry(record.max_drawdown ?? record.maxDrawdown)
  };
};

const mapResult = (payload: OptimizerJobResultPayload | null | undefined): OptimizerJobResultSnapshot | null => {
  if (!payload) {
    return null;
  }
  const bestParameters = normalizeRecord(payload.best_parameters ?? {});
  const metrics = normalizeRecord(payload.metrics ?? {});
  const combinationsRaw = Array.isArray(metrics.combinations)
    ? (metrics.combinations as unknown[])
    : [];
  const combinations: OptimizerCombinationResult[] = combinationsRaw
    .map((entry, index) => mapCombinationEntry(entry, index + 1))
    .filter((entry): entry is OptimizerCombinationResult => Boolean(entry));
  const rankings = normalizeRankings(metrics.rankings);
  const combinationCount = Math.max(
    combinations.length,
    Math.trunc(toNumber(metrics.combination_count ?? metrics.combinationCount, combinations.length))
  );
  const samples = Math.max(0, Math.trunc(toNumber(payload.samples, 0)));
  const completedAtRaw = payload.completed_at ?? null;
  const completedAt = typeof completedAtRaw === 'string' && completedAtRaw
    ? completedAtRaw
    : new Date().toISOString();
  return {
    bestParameters,
    metrics,
    samples,
    completedAt,
    combinations,
    rankings,
    combinationCount
  };
};

const mapJobPayload = (payload: OptimizerJobPayload): OptimizerJobItem => {
  const jobId = typeof payload.job_id === 'string' && payload.job_id ? payload.job_id : 'unknown-job';
  const strategyId = typeof payload.strategy_id === 'string' && payload.strategy_id ? payload.strategy_id : 'unknown-strategy';
  const objective = typeof payload.objective === 'string' && payload.objective ? payload.objective : 'sharpe';
  const progress = Math.max(0, Math.min(1, toNumber(payload.progress, 0)));
  const createdAt = typeof payload.created_at === 'string' && payload.created_at
    ? payload.created_at
    : new Date().toISOString();
  const updatedAt = typeof payload.updated_at === 'string' && payload.updated_at
    ? payload.updated_at
    : createdAt;
  const metadata = normalizeRecord(payload.metadata ?? {});
  const parameterSpace = normalizeParameterSpacePayload(payload.parameter_space ?? {});
  const result = mapResult(payload.result);
  return {
    id: jobId,
    strategyId,
    objective,
    status: toStatus(payload.status),
    progress,
    createdAt,
    updatedAt,
    metadata,
    parameterSpace,
    result,
    error: payload.error ?? null
  };
};

const normalizeTimestamp = (value: unknown): string | null => {
  if (typeof value === 'string' && value) {
    const date = new Date(value);
    if (!Number.isNaN(date.getTime())) {
      return date.toISOString();
    }
    return value;
  }
  return null;
};

const mapDomCoverage = (
  payload: OptimizerDomCoveragePayload
): OptimizerDomCoverageEntry => {
  const symbol = typeof payload.symbol === 'string' && payload.symbol ? payload.symbol : 'UNKNOWN';
  const status = typeof payload.status === 'string' && payload.status ? payload.status : 'unknown';
  return {
    symbol,
    status,
    samples: Math.max(0, Math.trunc(toNumber(payload.samples, 0))),
    startAt: normalizeTimestamp(payload.start_at),
    endAt: normalizeTimestamp(payload.end_at),
    generatedAt: normalizeTimestamp(payload.generated_at)
  };
};

const mapJobList = (items: OptimizerJobPayload[] | null | undefined): OptimizerJobItem[] => {
  if (!Array.isArray(items)) {
    return [];
  }
  return items.map((item) => mapJobPayload(item));
};

const sortJobsByUpdatedAt = (jobs: OptimizerJobItem[]): OptimizerJobItem[] => {
  return [...jobs].sort((a, b) => new Date(b.updatedAt).getTime() - new Date(a.updatedAt).getTime());
};

export const listOptimizerJobs = async (token: string): Promise<OptimizerJobItem[]> => {
  const response = await requestJson<OptimizerJobListResponse>('/optimizer/tasks', token);
  return sortJobsByUpdatedAt(mapJobList(response.items));
};

export const submitOptimizerJobRequest = async (
  token: string,
  params: OptimizerJobSubmissionParams
): Promise<OptimizerJobItem> => {
  const payload: Record<string, unknown> = {
    strategy_id: params.strategyId,
    objective: params.objective ?? 'sharpe',
    parameter_space: serializeParameterSpace(params.parameterSpace),
    metadata: params.metadata ?? {}
  };
  if (params.jobId) {
    payload.job_id = params.jobId;
  }
  const response = await requestJson<OptimizerJobResponse>(
    '/optimizer/tasks',
    token,
    {
      method: 'POST',
      body: JSON.stringify(payload)
    }
  );
  const job = response.job ?? null;
  if (!job) {
    throw new OptimizerApiError('优化器服务未返回任务信息');
  }
  return mapJobPayload(job);
};

export const getOptimizerJobSnapshot = async (token: string, jobId: string): Promise<OptimizerJobItem> => {
  const response = await requestJson<OptimizerJobResponse>(`/optimizer/tasks/${encodeURIComponent(jobId)}`, token);
  const job = response.job ?? null;
  if (!job) {
    throw new OptimizerApiError('未找到指定的优化任务');
  }
  return mapJobPayload(job);
};

export const getOptimizerJobResult = async (
  token: string,
  jobId: string
): Promise<OptimizerJobResultResponseData> => {
  const response = await requestJson<OptimizerJobResultResponsePayload>(
    `/optimizer/tasks/${encodeURIComponent(jobId)}/result`,
    token
  );
  const status = toStatus(response.status);
  const result = mapResult(response.result ?? null);
  return {
    jobId: typeof response.job_id === 'string' && response.job_id ? response.job_id : jobId,
    status,
    result,
    error: response.error ?? null
  };
};

export const mapOptimizerJobPayload = mapJobPayload;
export const mapOptimizerJobResultPayload = mapResult;

export const fetchOptimizerDomCoverage = async (
  token: string,
  symbol: string,
  limit?: number
): Promise<OptimizerDomCoverageEntry[]> => {
  if (!symbol) {
    return [];
  }
  const params = new URLSearchParams({ symbol });
  if (typeof limit === 'number' && Number.isFinite(limit)) {
    params.set('limit', String(Math.max(1, Math.trunc(limit))));
  }
  const response = await requestJson<OptimizerDomCoverageResponse>(
    `/optimizer/dom/coverage?${params.toString()}`,
    token
  );
  const items = Array.isArray(response.items) ? response.items : [];
  return items.map((item) => mapDomCoverage(item ?? {}));
};
