import type {
  OptimizerCombinationResult,
  OptimizerMetricRankings,
  OptimizerMetricSet,
  OptimizerDomCoverageEntry,
  OptimizerDomCoverageOverview,
  OptimizerJobItem,
  OptimizerJobResultSnapshot,
  OptimizerJobStatus,
  OptimizerParameterSpace,
  OptimizerResultRankings
} from '@features/optimizer/types';
import type {
  OptimizerPlan,
  OptimizerPlanCombinationAggregate,
  OptimizerPlanCombinationAggregateEntry,
  OptimizerPlanDownloadReference,
  OptimizerPlanParameters,
  OptimizerPlanReport,
  OptimizerPlanReportChunks,
  OptimizerPlanReportChunkProgress,
  OptimizerPlanReportChunkResult,
  OptimizerPlanRunResult
} from '@features/optimizerPlans/types';
import { resolveRequestUrl } from './config.js';

export interface OptimizerParameterSpacePayload {
  base?: Record<string, unknown> | null;
  features?: Record<string, Record<string, unknown>> | null;
}

export interface OptimizerJobPayload {
  id?: string;
  job_id?: string;
  legacy_job_id?: string | null;
  plan_id?: string | null;
  plan?: { id?: string | null; plan_id?: string | null; legacy_plan_id?: string | null } | null;
  strategy_id?: string | null;
  objective?: string;
  status?: string;
  progress?: number;
  created_at?: string;
  updated_at?: string;
  metadata?: Record<string, unknown> | null;
  parameter_space?: OptimizerParameterSpacePayload | Record<string, unknown> | null;
  result?: OptimizerJobResultPayload | null;
  error?: string | null;
  processed_combinations?: number | string | null;
  total_combinations?: number | string | null;
  eta_seconds?: number | string | null;
  processedCombinations?: number | string | null;
  totalCombinations?: number | string | null;
  etaSeconds?: number | string | null;
}

export interface OptimizerJobResultPayload {
  best_parameters?: Record<string, unknown> | null;
  summary?: Record<string, unknown> | null;
  horizons?: Record<string, Record<string, unknown>> | null;
  combinations?: unknown[] | null;
  combinations_uri?: string | null;
  metrics?: Record<string, unknown> | null; // legacy fallback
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
  id?: string;
  job_id?: string;
  legacy_job_id?: string | null;
  plan_id?: string | null;
  plan?: { id?: string | null; plan_id?: string | null; legacy_plan_id?: string | null } | null;
  status?: string;
  result?: OptimizerJobResultPayload | null;
  error?: string | null;
  processed_combinations?: number | string | null;
  total_combinations?: number | string | null;
  eta_seconds?: number | string | null;
  processedCombinations?: number | string | null;
  totalCombinations?: number | string | null;
  etaSeconds?: number | string | null;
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

export interface OptimizerDomSymbolsResponse {
  symbols?: string[] | null;
}

export interface OptimizerDomCoverageFilePayload {
  file?: string | null;
  path?: string | null;
  size?: number | string | null;
  rows?: number | string | null;
  modified_iso?: string | null;
  start_iso?: string | null;
  end_iso?: string | null;
}

export interface OptimizerDomCoverageSummaryPayload {
  symbol?: string | null;
  file_count?: number | string | null;
  displayed_files?: number | string | null;
  total_rows?: number | string | null;
  earliest_iso?: string | null;
  latest_iso?: string | null;
  files?: OptimizerDomCoverageFilePayload[] | null;
}

export interface OptimizerDomCoverageBatchResponse {
  items?: OptimizerDomCoverageSummaryPayload[] | null;
  errors?: Record<string, unknown> | null;
  symbols?: string[] | null;
}

export interface OptimizerPlanPayload {
  id?: string;
  plan_id?: string;
  legacy_plan_id?: string | null;
  name?: string;
  symbol?: string;
  algorithm?: string;
  base_metrics?: string[] | null;
  feature_metrics?: string[] | null;
  parameters?: Record<string, unknown> | null;
  start_date?: string | null;
  end_date?: string | null;
  frequency_minutes?: number | string | null;
  iterations?: number | string | null;
  created_at?: string | null;
  updated_at?: string | null;
  is_active?: boolean | string | null;
  last_run_at?: string | null;
}

export interface OptimizerParameterGroupPayload {
  plan_id?: string | null;
  plan?: { id?: string | null; plan_id?: string | null; legacy_plan_id?: string | null; name?: string | null } | null;
  plan_name?: string | null;
  symbol?: string | null;
  horizon?: string | null;
  metrics?: Record<string, unknown> | null;
  rankings?: Record<string, unknown> | null;
  top_by_sharpe?: Record<string, unknown> | null;
  top_by_return?: Record<string, unknown> | null;
  top_by_drawdown?: Record<string, unknown> | null;
}

export interface OptimizerParameterGroupRankings {
  sharpeRatio: number | null;
  totalReturn: number | null;
  maxDrawdown: number | null;
}

export interface OptimizerParameterGroup {
  planId: string;
  planName: string;
  symbol: string;
  horizon: string;
  metrics: OptimizerMetricSet;
  rankings: OptimizerParameterGroupRankings;
}

export interface OptimizerParameterGroupListResponse {
  groups?:
    | OptimizerParameterGroupPayload[]
    | Record<string, OptimizerParameterGroupPayload[] | null | undefined>
    | null;
}

export interface OptimizerMetadataPayload {
  algorithms?: string[] | null;
  base_metrics?: string[] | null;
  feature_metrics?: string[] | null;
  defaults?: Record<string, unknown> | null;
}

export interface OptimizerMetadataDefaults {
  [key: string]: unknown;
  frequency_minutes?: number | null;
}

export interface OptimizerMetadata {
  algorithms: string[];
  baseMetrics: string[];
  featureMetrics: string[];
  defaults: OptimizerMetadataDefaults;
}

export interface OptimizerPlanDataRangePayload {
  start_date?: string | null;
  end_date?: string | null;
}

export interface OptimizerPlanDataRange {
  startDate: string | null;
  endDate: string | null;
}

export interface OptimizerPlanResponsePayload {
  plan?: OptimizerPlanPayload | null;
}

export interface OptimizerPlanListResponsePayload {
  plans?: OptimizerPlanPayload[] | null;
}

export interface OptimizerPlanReportPayload {
  task_id?: string;
  job_id?: string | null;
  state?: string;
  created_at?: string | null;
  completed_at?: string | null;
  report?: Record<string, unknown> | null;
  runtime?: Record<string, unknown> | null;
  message?: string | null;
}

export interface OptimizerPlanReportListResponsePayload {
  reports?: OptimizerPlanReportPayload[] | null;
}

export interface OptimizerPlanCombinationEntryPayload {
  taskId?: string | null;
  jobId?: string | null;
  combinationIndex?: number | string | null;
  feature?: string | null;
  completedAt?: string | null;
  score?: number | string | null;
  metrics?: Record<string, unknown> | null;
  summary?: Record<string, unknown> | null;
  horizons?: Record<string, Record<string, unknown>> | null;
  horizonColumns?: Record<string, unknown> | null;
  parametersJson?: string | null;
  parameters?: Record<string, unknown> | null;
}

export interface OptimizerPlanCombinationListResponsePayload {
  planId?: string | null;
  total?: number | string | null;
  offset?: number | string | null;
  limit?: number | string | null;
  sortBy?: string | null;
  sortOrder?: string | null;
  metrics?: unknown;
  summaryFields?: unknown;
  horizonFields?: unknown;
  entries?: OptimizerPlanCombinationEntryPayload[] | null;
}

export interface OptimizerPlanRunResponsePayload {
  plan?: OptimizerPlanPayload | null;
  report?: OptimizerPlanReportPayload | null;
}

export interface StopOptimizerTaskResponsePayload {
  accepted?: boolean | string | null;
  status?: string | null;
}

export interface DeleteOptimizerTaskResponsePayload {
  deleted?: boolean | string | null;
  status?: string | null;
}

export interface GenerateOptimizerStrategyParams {
  strategyName: string;
  planId?: string | null;
  taskId?: string | null;
  baseParameters: Record<string, unknown>;
  featureParameters: Record<string, unknown>;
}

export interface GenerateOptimizerStrategyResponsePayload {
  file_path?: string | null;
  strategy_name?: string | null;
  status?: string | null;
}

export interface GenerateOptimizerStrategyResult {
  filePath: string | null;
  strategyName: string | null;
  status: string | null;
}

export interface StreamedCombinationSampleOptions {
  limit?: number;
  chunk?: number | string;
  downloadId?: string | null;
  signal?: AbortSignal;
}

export type StreamedCombinationDownloadFormat = 'json' | 'csv';

export interface StreamedCombinationDownloadOptions {
  format: StreamedCombinationDownloadFormat;
  chunk?: number | string;
  downloadId?: string | null;
  signal?: AbortSignal;
}

export interface StreamedCombinationDownloadResult {
  blob: Blob;
  filename: string | null;
  contentType: string | null;
}

export interface OptimizerPlanParameterMutation {
  base?: Record<string, unknown>;
  features?: Record<string, Record<string, unknown>>;
}

export interface OptimizerPlanMutationParams {
  name?: string;
  symbol?: string;
  algorithm?: string;
  baseMetrics?: string[];
  featureMetrics?: string[];
  parameters?: OptimizerPlanParameterMutation;
  startDate?: string | null;
  endDate?: string | null;
  frequencyMinutes?: number | null;
  iterations?: number | null;
}

export interface OptimizerJobResultResponseData {
  jobId: string;
  legacyJobId: string | null;
  planId: string;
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

const mapPlanParameters = (raw: unknown): OptimizerPlanParameters => {
  const record = normalizeRecord(raw ?? {});
  const hasBase = Object.prototype.hasOwnProperty.call(record, 'base');
  const hasFeatures = Object.prototype.hasOwnProperty.call(record, 'features');

  const base = hasBase ? normalizeRecord(record.base) : {};
  const features: Record<string, Record<string, unknown>> = {};

  if (hasFeatures && record.features && typeof record.features === 'object' && !Array.isArray(record.features)) {
    for (const [metric, payload] of Object.entries(record.features as Record<string, unknown>)) {
      features[metric] = normalizeRecord(payload);
    }
  }

  if (hasBase || hasFeatures) {
    return { base, features };
  }

  return { base: record, features: {} };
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

const mapMetricSet = (value: unknown, fallbackScore: number): OptimizerMetricSet => {
  const record = normalizeRecord(value ?? {});
  const sharpeRatio = toNumber(record.sharpe_ratio ?? record.sharpeRatio, 0);
  const maxDrawdown = toNumber(record.max_drawdown ?? record.maxDrawdown, 0);
  const totalReturn = toNumber(
    record.total_return ?? record.totalReturn ?? record.average_return ?? record.return ?? 0,
    0
  );
  const score = toNumber(record.score, fallbackScore);
  return { sharpeRatio, maxDrawdown, totalReturn, score };
};

const looksLikeHorizonEntry = (value: unknown): boolean => {
  if (!value || typeof value !== 'object') {
    return false;
  }
  const record = value as Record<string, unknown>;
  return (
    Object.prototype.hasOwnProperty.call(record, 'sharpe_ratio') ||
    Object.prototype.hasOwnProperty.call(record, 'sharpeRatio') ||
    Object.prototype.hasOwnProperty.call(record, 'total_return') ||
    Object.prototype.hasOwnProperty.call(record, 'totalReturn') ||
    Object.prototype.hasOwnProperty.call(record, 'average_return') ||
    Object.prototype.hasOwnProperty.call(record, 'max_drawdown') ||
    Object.prototype.hasOwnProperty.call(record, 'maxDrawdown')
  );
};

const resolveHorizonSource = (record: Record<string, unknown>): Record<string, unknown> | null => {
  const candidateKeys = ['horizon_statistics', 'horizons', 'horizon_metrics'] as const;
  for (const key of candidateKeys) {
    const candidate = record[key];
    if (candidate && typeof candidate === 'object' && !Array.isArray(candidate)) {
      return candidate as Record<string, unknown>;
    }
  }
  const filteredEntries = Object.entries(record).filter(([, entry]) => looksLikeHorizonEntry(entry));
  if (filteredEntries.length === 0) {
    return null;
  }
  return Object.fromEntries(filteredEntries);
};

const mapHorizonMetrics = (value: unknown): Record<string, OptimizerMetricSet> => {
  if (!value || typeof value !== 'object') {
    return {};
  }
  const source = resolveHorizonSource(value as Record<string, unknown>);
  if (!source) {
    return {};
  }
  const result: Record<string, OptimizerMetricSet> = {};
  for (const [horizon, entry] of Object.entries(source)) {
    if (typeof horizon !== 'string' || !horizon.trim() || !looksLikeHorizonEntry(entry)) {
      continue;
    }
    const record = normalizeRecord(entry ?? {});
    const sharpeRatio = toNumber(record.sharpe_ratio ?? record.sharpeRatio, 0);
    const maxDrawdown = toNumber(record.max_drawdown ?? record.maxDrawdown, 0);
    const totalReturn = toNumber(
      record.total_return ?? record.totalReturn ?? record.average_return ?? record.return ?? 0,
      0
    );
    const score = toNumber(record.score, 0);
    result[horizon] = { sharpeRatio, maxDrawdown, totalReturn, score };
  }
  return result;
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
  const score = toNumber(metricRecord.score ?? record.score, 0);
  const metrics = mapMetricSet({ ...metricRecord, score }, score);
  const horizons = mapHorizonMetrics(
    metricRecord.horizon_statistics ??
      metricRecord.horizons ??
      metricRecord.horizon_metrics ??
      metricRecord
  );
  return {
    index,
    feature,
    parameters,
    metrics: { ...metrics, horizons }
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

const mapMetricRankings = (value: unknown): OptimizerMetricRankings => {
  if (Array.isArray(value)) {
    return { overall: normalizeRankingEntry(value), horizons: {} };
  }
  if (!value || typeof value !== 'object') {
    return { overall: [], horizons: {} };
  }
  const record = value as Record<string, unknown>;
  const overallSource = record.overall ?? record.global ?? record.rankings ?? record;
  const overall = Array.isArray(overallSource)
    ? normalizeRankingEntry(overallSource)
    : normalizeRankingEntry(record.list ?? []);
  const horizonsRaw = record.horizons ?? record.per_horizon ?? record.by_horizon;
  const horizons: Record<string, number[]> = {};
  if (horizonsRaw && typeof horizonsRaw === 'object') {
    for (const [horizon, rankings] of Object.entries(horizonsRaw as Record<string, unknown>)) {
      if (typeof horizon === 'string' && horizon.trim()) {
        horizons[horizon] = normalizeRankingEntry(rankings);
      }
    }
  }
  return { overall, horizons };
};

const normalizeRankings = (value: unknown): OptimizerResultRankings => {
  if (!value || typeof value !== 'object') {
    return {
      sharpeRatio: { overall: [], horizons: {} },
      totalReturn: { overall: [], horizons: {} },
      maxDrawdown: { overall: [], horizons: {} }
    };
  }
  const record = value as Record<string, unknown>;
  return {
    sharpeRatio: mapMetricRankings(record.sharpe_ratio ?? record.sharpeRatio),
    totalReturn: mapMetricRankings(record.total_return ?? record.totalReturn),
    maxDrawdown: mapMetricRankings(record.max_drawdown ?? record.maxDrawdown)
  };
};

const toNullableNumber = (value: unknown): number | null => {
  if (value === null || value === undefined || value === '') {
    return null;
  }
  const numeric = toNumber(value, Number.NaN);
  return Number.isNaN(numeric) ? null : numeric;
};

const toBooleanValue = (value: unknown): boolean => {
  if (typeof value === 'boolean') {
    return value;
  }
  if (typeof value === 'string') {
    const normalised = value.trim().toLowerCase();
    if (normalised === 'true') {
      return true;
    }
    if (normalised === 'false') {
      return false;
    }
  }
  if (typeof value === 'number') {
    return value !== 0;
  }
  return false;
};

const normalizeString = (value: unknown): string | null => {
  if (typeof value === 'string' && value.trim()) {
    return value.trim();
  }
  return null;
};

const normalizeStringArray = (value: unknown): string[] => {
  if (!Array.isArray(value)) {
    return [];
  }
  return value
    .map((entry) => (typeof entry === 'string' ? entry : String(entry)))
    .map((entry) => entry.trim())
    .filter((entry) => entry.length > 0);
};

const toOptionalNumber = (value: unknown): number | null => {
  const numeric = toNumber(value, Number.NaN);
  return Number.isNaN(numeric) ? null : numeric;
};

const pickString = (value: unknown): string | null => {
  if (typeof value === 'string') {
    const trimmed = value.trim();
    return trimmed ? trimmed : null;
  }
  return null;
};

const pickFirstString = (value: unknown): string | null => {
  const direct = pickString(value);
  if (direct) {
    return direct;
  }
  if (Array.isArray(value)) {
    for (const item of value) {
      const candidate = pickString(item);
      if (candidate) {
        return candidate;
      }
    }
  }
  return null;
};

const normalizeDownloadReference = (
  uri: string | null,
  id: string | null,
  chunk?: number | null
): OptimizerPlanDownloadReference | null => {
  const normalizedUri = typeof uri === 'string' && uri.trim() ? uri.trim() : null;
  const normalizedId = typeof id === 'string' && id.trim() ? id.trim() : null;
  const normalizedChunk = chunk ?? null;
  if (!normalizedUri && !normalizedId) {
    return null;
  }
  return { uri: normalizedUri, id: normalizedId, chunk: normalizedChunk };
};

const readDownloadReferenceFromRecord = (
  value: unknown,
  fallbackChunk?: number | null
): OptimizerPlanDownloadReference | null => {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    return null;
  }
  const record = value as Record<string, unknown>;
  const uri =
    pickFirstString(record['download_uri']) ??
    pickFirstString(record['downloadUri']) ??
    pickFirstString(record['uri']) ??
    pickFirstString(record['href']) ??
    pickFirstString(record['combinations_uri']) ??
    pickFirstString(record['combinationsUri']);
  const id =
    pickFirstString(record['download_id']) ??
    pickFirstString(record['downloadId']) ??
    pickFirstString(record['dataset_id']) ??
    pickFirstString(record['datasetId']) ??
    pickFirstString(record['id']);
  const chunk =
    toNullableNumber(record['chunk']) ??
    toNullableNumber(record['chunk_index']) ??
    toNullableNumber(record['chunkIndex']) ??
    toNullableNumber(record['index']) ??
    toNullableNumber(record['position']) ??
    fallbackChunk ??
    null;
  return normalizeDownloadReference(uri, id, chunk);
};

const mergeDownloadReferences = (
  ...references: Array<OptimizerPlanDownloadReference | null | undefined>
): OptimizerPlanDownloadReference | null => {
  let uri: string | null = null;
  let id: string | null = null;
  let chunk: number | null = null;
  for (const reference of references) {
    if (!reference) {
      continue;
    }
    if (!uri && reference.uri) {
      uri = reference.uri;
    }
    if (!id && reference.id) {
      id = reference.id;
    }
    if (chunk === null && reference.chunk !== undefined) {
      chunk = reference.chunk ?? null;
    }
  }
  return normalizeDownloadReference(uri, id, chunk);
};

const mapChunkResult = (
  value: unknown,
  fallbackIndex: number | null
): OptimizerPlanReportChunkResult | null => {
  if (!value || typeof value !== 'object') {
    return null;
  }
  const record = normalizeRecord(value);
  const summary = normalizeRecord(record.summary ?? {});
  const download =
    readDownloadReferenceFromRecord(record.download, fallbackIndex) ??
    readDownloadReferenceFromRecord(record, fallbackIndex);
  const completedAt = normalizeTimestamp(
    record.completed_at ?? record.completedAt
  );
  const samples = toNullableNumber(record.samples);
  const horizonsRaw = record.horizons;
  let horizons: Record<string, OptimizerMetricSet> | undefined;
  if (horizonsRaw && typeof horizonsRaw === 'object' && !Array.isArray(horizonsRaw)) {
    horizons = {};
    for (const [horizon, payload] of Object.entries(
      horizonsRaw as Record<string, unknown>
    )) {
      if (!horizon) {
        continue;
      }
      if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
        continue;
      }
      const metrics = mapMetricSet(payload, toNumber((payload as Record<string, unknown>).score, 0));
      horizons[horizon] = metrics;
    }
  }
  return {
    index: fallbackIndex,
    summary,
    samples,
    download,
    completedAt,
    horizons
  };
};

const mapChunkResultMap = (
  value: unknown
): Record<string, OptimizerPlanReportChunkResult> => {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    return {};
  }
  const record = value as Record<string, unknown>;
  const results: Record<string, OptimizerPlanReportChunkResult> = {};
  for (const [key, payload] of Object.entries(record)) {
    const index = Number.isFinite(Number(key)) ? Number(key) : null;
    const mapped = mapChunkResult(payload, index);
    if (mapped) {
      results[key] = mapped;
    }
  }
  return results;
};

const mapChunkProgressEntry = (
  value: unknown
): OptimizerPlanReportChunkProgress | null => {
  if (!value || typeof value !== 'object') {
    return null;
  }
  const record = normalizeRecord(value);
  const chunk = toNullableNumber(record.chunk);
  const index = toNullableNumber(record.index);
  const total = toNullableNumber(record.total ?? record.chunks);
  const samples = toNullableNumber(record.samples ?? record.evaluated);
  const rawPercent = toNullableNumber(record.percent ?? record.progress);
  let percent = rawPercent;
  if (percent != null && percent <= 1) {
    percent = percent * 100;
  }
  const status = pickString(record.status);
  const updatedAt = normalizeTimestamp(
    record.updated_at ?? record.updatedAt
  );
  const download =
    readDownloadReferenceFromRecord(record.download, chunk ?? index ?? null) ??
    readDownloadReferenceFromRecord(record, chunk ?? index ?? null);
  const message = pickString(record.message);
  return {
    chunk,
    index,
    total,
    percent,
    status,
    updatedAt,
    samples,
    download,
    message
  };
};

const mapChunkProgressMap = (
  value: unknown
): Record<string, OptimizerPlanReportChunkProgress> => {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    return {};
  }
  const record = value as Record<string, unknown>;
  const progress: Record<string, OptimizerPlanReportChunkProgress> = {};
  for (const [key, payload] of Object.entries(record)) {
    const mapped = mapChunkProgressEntry(payload);
    if (mapped) {
      progress[key] = mapped;
    }
  }
  return progress;
};

const mapReportChunks = (value: unknown): OptimizerPlanReportChunks | null => {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    return null;
  }
  const record = value as Record<string, unknown>;
  const count = toNullableNumber(record.count);
  const completed = toNullableNumber(record.completed);
  const size = toNullableNumber(record.size);
  const completedChunks = Array.isArray(record.completed_chunks)
    ? (record.completed_chunks as unknown[])
        .map((entry) => toNullableNumber(entry))
        .filter((entry): entry is number => entry != null)
    : [];
  const staging = mapChunkResult(record.staging, null);
  const results = mapChunkResultMap(record.results);
  const progress = mapChunkProgressMap(record.progress);
  const download =
    readDownloadReferenceFromRecord(record.download, null) ??
    readDownloadReferenceFromRecord(record, null);
  return {
    count,
    completed,
    size,
    completedChunks,
    staging,
    results,
    progress,
    download
  };
};

const mapLastProgress = (value: unknown): Record<string, unknown> | null => {
  if (!value || typeof value !== 'object') {
    return null;
  }
  return normalizeRecord(value);
};

const mapReportSummary = (value: unknown): Record<string, unknown> => {
  if (!value || typeof value !== 'object') {
    return {};
  }
  return normalizeRecord(value);
};

const extractCombinationArray = (value: unknown): unknown[] => {
  if (Array.isArray(value)) {
    return value;
  }
  if (!value || typeof value !== 'object') {
    return [];
  }
  const record = value as Record<string, unknown>;
  for (const key of ['combinations', 'items', 'data', 'rows']) {
    const candidate = record[key];
    if (Array.isArray(candidate)) {
      return candidate;
    }
  }
  return [];
};

const parseContentDispositionFilename = (value: string | null): string | null => {
  if (!value) {
    return null;
  }
  const utf8Match = value.match(/filename\*=UTF-8''([^;]+)/i);
  if (utf8Match?.[1]) {
    try {
      return decodeURIComponent(utf8Match[1]);
    } catch (error) {
      return utf8Match[1];
    }
  }
  const plainMatch = value.match(/filename="?([^";]+)"?/i);
  if (plainMatch?.[1]) {
    return plainMatch[1];
  }
  return null;
};

const mapResult = (payload: OptimizerJobResultPayload | null | undefined): OptimizerJobResultSnapshot | null => {
  if (!payload) {
    return null;
  }
  const bestParameters = normalizeRecord(payload.best_parameters ?? {});
  const summary = normalizeRecord(payload.summary ?? payload.metrics ?? {});
  const horizonsRaw = normalizeRecord(
    payload.horizons ??
      summary.horizons ??
      summary.horizon_statistics ??
      summary.horizonMetrics ??
      {}
  );
  const horizonMetrics = mapHorizonMetrics(horizonsRaw);
  if (Object.keys(horizonMetrics).length > 0) {
    summary.horizons = horizonMetrics;
  }
  const combinationsSource = Array.isArray(payload.combinations)
    ? (payload.combinations as unknown[])
    : Array.isArray(summary.combinations)
    ? (summary.combinations as unknown[])
    : [];
  const combinations: OptimizerCombinationResult[] = combinationsSource
    .map((entry, index) => mapCombinationEntry(entry, index + 1))
    .filter((entry): entry is OptimizerCombinationResult => Boolean(entry));
  const rankings = normalizeRankings(summary.rankings);
  const combinationCount = Math.max(
    combinations.length,
    Math.trunc(
      toNumber(
        summary.combination_count ?? summary.combinationCount,
        combinations.length
      )
    )
  );
  const samples = Math.max(0, Math.trunc(toNumber(payload.samples, 0)));
  const completedAtRaw = payload.completed_at ?? null;
  const completedAt = typeof completedAtRaw === 'string' && completedAtRaw
    ? completedAtRaw
    : new Date().toISOString();
  const combinationsUri = typeof payload.combinations_uri === 'string' && payload.combinations_uri
    ? payload.combinations_uri
    : typeof summary.combinations_uri === 'string' && summary.combinations_uri
    ? (summary.combinations_uri as string)
    : null;
  return {
    bestParameters,
    summary,
    samples,
    completedAt,
    combinations,
    combinationsUri,
    rankings,
    horizonMetrics,
    combinationCount
  };
};

const extractPlanIdentifier = (value: unknown): string | null => {
  if (!value || typeof value !== 'object') {
    return null;
  }
  const record = value as Record<string, unknown>;
  return (
    normalizeString(record['id']) ??
    normalizeString(record['plan_id']) ??
    normalizeString(record['planId']) ??
    normalizeString(record['legacy_plan_id']) ??
    normalizeString(record['legacyPlanId']) ??
    null
  );
};

const resolvePlanId = (
  planId: unknown,
  metadata: Record<string, unknown>,
  fallback: string,
  planDetails?: unknown
): string => {
  const direct = normalizeString(planId);
  if (direct) {
    return direct;
  }
  const nestedPlan = extractPlanIdentifier(planDetails);
  if (nestedPlan) {
    return nestedPlan;
  }
  const metadataPlan =
    normalizeString(metadata['plan_id']) ??
    normalizeString(metadata['planId']) ??
    normalizeString(metadata['legacy_plan_id']) ??
    normalizeString(metadata['legacyPlanId']);
  if (metadataPlan) {
    return metadataPlan;
  }
  const nestedMetadataPlan = metadata['plan'];
  if (nestedMetadataPlan && typeof nestedMetadataPlan === 'object') {
    const nestedId = extractPlanIdentifier(nestedMetadataPlan);
    if (nestedId) {
      return nestedId;
    }
  }
  return fallback;
};

const resolveStrategyId = (
  strategyId: unknown,
  metadata: Record<string, unknown>,
  fallback: string
): string => {
  const direct = normalizeString(strategyId);
  if (direct) {
    return direct;
  }
  const metadataStrategy =
    normalizeString(metadata['strategy_id']) ??
    normalizeString(metadata['strategyId']) ??
    normalizeString(metadata['legacy_strategy_id']) ??
    normalizeString(metadata['legacyStrategyId']);
  if (metadataStrategy) {
    return metadataStrategy;
  }
  const nestedStrategy = metadata['strategy'];
  if (nestedStrategy && typeof nestedStrategy === 'object') {
    const nestedId =
      normalizeString((nestedStrategy as { id?: unknown }).id) ??
      normalizeString((nestedStrategy as { legacy_strategy_id?: unknown }).legacy_strategy_id) ??
      normalizeString((nestedStrategy as { legacyStrategyId?: unknown }).legacyStrategyId);
    if (nestedId) {
      return nestedId;
    }
  }
  return fallback;
};

const mapJobPayload = (payload: OptimizerJobPayload): OptimizerJobItem => {
  const metadata = normalizeRecord(payload.metadata ?? {});
  const jobId =
    normalizeString(payload.id) ??
    normalizeString(payload.legacy_job_id) ??
    normalizeString(payload.job_id) ??
    normalizeString(metadata['id']) ??
    normalizeString(metadata['job_id']) ??
    normalizeString(metadata['jobId']) ??
    normalizeString(metadata['legacy_job_id']) ??
    normalizeString(metadata['legacyJobId']) ??
    'unknown-job';
  const objective = typeof payload.objective === 'string' && payload.objective ? payload.objective : 'sharpe';
  const progress = Math.max(0, Math.min(1, toNumber(payload.progress, 0)));
  const createdAt = typeof payload.created_at === 'string' && payload.created_at
    ? payload.created_at
    : new Date().toISOString();
  const updatedAt = typeof payload.updated_at === 'string' && payload.updated_at
    ? payload.updated_at
    : createdAt;
  const legacyJobId =
    normalizeString(payload.legacy_job_id) ??
    normalizeString(payload.job_id) ??
    normalizeString(metadata['legacy_job_id']) ??
    normalizeString(metadata['legacyJobId']) ??
    normalizeString(metadata['job_id']) ??
    normalizeString(metadata['jobId']) ??
    null;
  const planIdCandidate = payload.plan_id ?? extractPlanIdentifier(payload.plan);
  const planId = resolvePlanId(planIdCandidate, metadata, jobId, payload.plan);
  const strategyId = resolveStrategyId(payload.strategy_id, metadata, 'unknown-strategy');
  const parameterSpace = normalizeParameterSpacePayload(payload.parameter_space ?? {});
  const result = mapResult(payload.result);
  const progressMeta =
    metadata['_progress'] && typeof metadata['_progress'] === 'object'
      ? (metadata['_progress'] as Record<string, unknown>)
      : null;
  const lastProgressMeta =
    metadata['_last_progress'] && typeof metadata['_last_progress'] === 'object'
      ? (metadata['_last_progress'] as Record<string, unknown>)
      : null;
  const processedCombinations =
    toNullableNumber(payload.processed_combinations ?? payload.processedCombinations) ??
    toNullableNumber(progressMeta?.['processed_combinations'] ?? progressMeta?.['processed']) ??
    toNullableNumber(
      lastProgressMeta?.['processed_combinations'] ?? lastProgressMeta?.['processed']
    ) ??
    null;
  const totalCombinations =
    toNullableNumber(payload.total_combinations ?? payload.totalCombinations) ??
    toNullableNumber(progressMeta?.['total_combinations'] ?? progressMeta?.['total']) ??
    toNullableNumber(lastProgressMeta?.['total_combinations'] ?? lastProgressMeta?.['total']) ??
    null;
  const etaSeconds =
    toNullableNumber(payload.eta_seconds ?? payload.etaSeconds) ??
    toNullableNumber(progressMeta?.['eta_seconds'] ?? progressMeta?.['etaSeconds']) ??
    toNullableNumber(lastProgressMeta?.['eta_seconds'] ?? lastProgressMeta?.['etaSeconds']) ??
    null;
  return {
    id: jobId,
    legacyJobId,
    planId,
    strategyId,
    objective,
    status: toStatus(payload.status),
    progress,
    createdAt,
    updatedAt,
    metadata,
    parameterSpace,
    result,
    error: payload.error ?? null,
    processedCombinations,
    totalCombinations,
    etaSeconds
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

const normalizeSymbolList = (value: unknown): string[] => {
  if (!Array.isArray(value)) {
    return [];
  }
  const seen = new Set<string>();
  const result: string[] = [];
  for (const entry of value) {
    const normalized = normalizeString(entry)?.toUpperCase();
    if (!normalized || seen.has(normalized)) {
      continue;
    }
    seen.add(normalized);
    result.push(normalized);
  }
  return result;
};

const normalizeErrorRecord = (value: unknown): Record<string, string> => {
  if (!value || typeof value !== 'object') {
    return {};
  }
  const record: Record<string, string> = {};
  for (const [rawKey, rawValue] of Object.entries(value as Record<string, unknown>)) {
    const key = normalizeString(rawKey)?.toUpperCase();
    if (!key) {
      continue;
    }
    if (typeof rawValue === 'string') {
      const trimmed = rawValue.trim();
      if (trimmed) {
        record[key] = trimmed;
      }
      continue;
    }
    if (rawValue instanceof Error) {
      record[key] = rawValue.message;
      continue;
    }
    if (rawValue !== null && rawValue !== undefined) {
      record[key] = String(rawValue);
    }
  }
  return record;
};

const mapDomCoverageFile = (
  symbol: string,
  status: string,
  payload: OptimizerDomCoverageFilePayload | null | undefined
): OptimizerDomCoverageEntry => {
  return mapDomCoverage({
    symbol,
    status,
    samples: payload?.rows ?? null,
    start_at: payload?.start_iso ?? null,
    end_at: payload?.end_iso ?? null,
    generated_at: payload?.modified_iso ?? null
  });
};

const mapDomCoverageOverviewPayload = (
  payload: OptimizerDomCoverageSummaryPayload | null | undefined,
  error: string | null
): OptimizerDomCoverageOverview => {
  const symbol = normalizeString(payload?.symbol)?.toUpperCase() ?? 'UNKNOWN';
  const fileCount = Math.max(0, Math.trunc(toNumber(payload?.file_count, 0)));
  const rawFiles = Array.isArray(payload?.files) ? payload.files ?? [] : [];
  const filesLength = rawFiles.length || fileCount;
  const displayedFiles = Math.max(0, Math.trunc(toNumber(payload?.displayed_files, filesLength)));
  const totalRows = Math.max(0, Math.trunc(toNumber(payload?.total_rows, 0)));
  const status = error ? 'error' : fileCount > 0 ? 'ready' : 'missing';
  const summary = mapDomCoverage({
    symbol,
    status,
    samples: totalRows,
    start_at: payload?.earliest_iso ?? null,
    end_at: payload?.latest_iso ?? null,
    generated_at: null
  });
  const files = rawFiles.map((file) => mapDomCoverageFile(symbol, status, file));
  return {
    symbol,
    summary,
    files,
    fileCount,
    displayedFiles,
    totalRows,
    error
  };
};

const createDomCoveragePlaceholder = (
  symbol: string,
  status: string,
  error: string | null
): OptimizerDomCoverageOverview => {
  const normalized = symbol.trim().toUpperCase() || 'UNKNOWN';
  return {
    symbol: normalized,
    summary: mapDomCoverage({
      symbol: normalized,
      status,
      samples: 0,
      start_at: null,
      end_at: null,
      generated_at: null
    }),
    files: [],
    fileCount: 0,
    displayedFiles: 0,
    totalRows: 0,
    error
  };
};

const mapJobList = (items: OptimizerJobPayload[] | null | undefined): OptimizerJobItem[] => {
  if (!Array.isArray(items)) {
    return [];
  }
  return items.map((item) => mapJobPayload(item));
};

const mapPlanPayload = (payload: OptimizerPlanPayload): OptimizerPlan => {
  const planId =
    normalizeString(payload.id) ??
    normalizeString(payload.plan_id) ??
    normalizeString(payload.legacy_plan_id) ??
    'plan-unknown';
  const legacyPlanId =
    normalizeString(payload.legacy_plan_id) ?? normalizeString(payload.plan_id) ?? null;
  const createdAt = normalizeTimestamp(payload.created_at) ?? new Date().toISOString();
  const updatedAt = normalizeTimestamp(payload.updated_at) ?? createdAt;
  return {
    id: planId,
    legacyId: legacyPlanId,
    name: normalizeString(payload.name) ?? '未命名计划',
    symbol: normalizeString(payload.symbol)?.toUpperCase() ?? 'UNKNOWN',
    algorithm: normalizeString(payload.algorithm) ?? 'grid',
    baseMetrics: normalizeStringArray(payload.base_metrics ?? []),
    featureMetrics: normalizeStringArray(payload.feature_metrics ?? []),
    parameters: mapPlanParameters(payload.parameters ?? {}),
    startDate: normalizeString(payload.start_date),
    endDate: normalizeString(payload.end_date),
    frequencyMinutes: toNullableNumber(payload.frequency_minutes),
    iterations: toNullableNumber(payload.iterations),
    createdAt,
    updatedAt,
    isActive: toBooleanValue(payload.is_active),
    lastRunAt: normalizeTimestamp(payload.last_run_at),
  };
};

const mapPlanReportPayload = (payload: OptimizerPlanReportPayload): OptimizerPlanReport => {
  const reportRecord = payload.report ? normalizeRecord(payload.report) : null;
  const runtimeRecord = payload.runtime ? normalizeRecord(payload.runtime) : null;
  const summarySource = reportRecord?.summary ?? runtimeRecord?.summary;
  const summary = mapReportSummary(summarySource);
  const chunkPayload =
    mapReportChunks(reportRecord?.chunks) ?? mapReportChunks(runtimeRecord?.chunks);
  const lastProgressSource =
    runtimeRecord?.['_last_progress'] ??
    runtimeRecord?.last_progress ??
    runtimeRecord?.lastProgress ??
    reportRecord?.['_last_progress'] ??
    reportRecord?.last_progress ??
    reportRecord?.lastProgress ??
    null;
  const lastProgress = mapLastProgress(lastProgressSource);
  const reportDownload =
    mergeDownloadReferences(
      readDownloadReferenceFromRecord(reportRecord?.download, null),
      readDownloadReferenceFromRecord(reportRecord, null)
    ) ?? null;
  const runtimeDownload =
    mergeDownloadReferences(
      readDownloadReferenceFromRecord(runtimeRecord?.download, null),
      readDownloadReferenceFromRecord(runtimeRecord, null)
    ) ?? null;
  const summaryDownload = readDownloadReferenceFromRecord(summary, null);
  const chunkDownload = chunkPayload?.download ?? null;
  const download = mergeDownloadReferences(
    reportDownload,
    summaryDownload,
    chunkDownload,
    runtimeDownload
  );
  return {
    taskId: normalizeString(payload.task_id) ?? 'unknown-task',
    state: normalizeString(payload.state) ?? 'unknown',
    jobId: normalizeString(payload.job_id) ?? null,
    createdAt: normalizeTimestamp(payload.created_at) ?? new Date().toISOString(),
    completedAt: normalizeTimestamp(payload.completed_at),
    report: reportRecord,
    runtime: runtimeRecord,
    message: normalizeString(payload.message),
    summary,
    download,
    chunks: chunkPayload,
    lastProgress,
  };
};

export const mapOptimizerPlanReportPayload = mapPlanReportPayload;

const parseCombinationParameters = (value: unknown): Record<string, unknown> => {
  if (!value) {
    return {};
  }
  if (typeof value === 'string') {
    try {
      const parsed = JSON.parse(value);
      return normalizeRecord(parsed);
    } catch (error) {
      return {};
    }
  }
  if (typeof value === 'object' && !Array.isArray(value)) {
    return normalizeRecord(value);
  }
  return {};
};

const stringifyParameters = (parameters: Record<string, unknown>): string => {
  try {
    return JSON.stringify(parameters, null, 2);
  } catch (error) {
    return '{}';
  }
};

const coerceOptionalInteger = (value: unknown): number | null => {
  const numeric = Math.trunc(toNumber(value, Number.NaN));
  return Number.isFinite(numeric) ? numeric : null;
};

const coerceOptionalNumber = (value: unknown): number | null => {
  if (value === null || value === undefined) {
    return null;
  }
  const numeric = toNumber(value, Number.NaN);
  return Number.isFinite(numeric) ? numeric : null;
};

const numericPattern = /^[-+]?\d*(?:\.\d+)?$/;

const mapCombinationFieldValue = (value: unknown): number | string | null => {
  if (value === null || value === undefined) {
    return null;
  }
  if (typeof value === 'number' && Number.isFinite(value)) {
    return value;
  }
  if (typeof value === 'string') {
    const trimmed = value.trim();
    if (!trimmed) {
      return null;
    }
    if (numericPattern.test(trimmed)) {
      const parsed = Number.parseFloat(trimmed);
      if (Number.isFinite(parsed)) {
        return parsed;
      }
    }
    return trimmed;
  }
  if (typeof value === 'boolean') {
    return value ? 1 : 0;
  }
  return String(value);
};

const mapCombinationFieldRecord = (
  value: Record<string, unknown> | null | undefined
): Record<string, number | string | null> => {
  if (!value || typeof value !== 'object') {
    return {};
  }
  const result: Record<string, number | string | null> = {};
  for (const [key, entry] of Object.entries(value)) {
    if (typeof key !== 'string' || !key) {
      continue;
    }
    result[key] = mapCombinationFieldValue(entry);
  }
  return result;
};

const mapCombinationHorizonRecord = (
  value: Record<string, Record<string, unknown>> | null | undefined
): Record<string, Record<string, number | string | null>> => {
  if (!value || typeof value !== 'object') {
    return {};
  }
  const result: Record<string, Record<string, number | string | null>> = {};
  for (const [horizon, metrics] of Object.entries(value)) {
    if (typeof horizon !== 'string' || !horizon) {
      continue;
    }
    result[horizon] = mapCombinationFieldRecord(metrics ?? {});
  }
  return result;
};

const mapPlanCombinationEntry = (
  payload: OptimizerPlanCombinationEntryPayload
): OptimizerPlanCombinationAggregateEntry => {
  const taskId = normalizeString(payload.taskId) ?? 'unknown-task';
  const jobId = normalizeString(payload.jobId);
  const combinationIndex = coerceOptionalInteger(payload.combinationIndex);
  const feature = normalizeString(payload.feature);
  const completedAt = normalizeTimestamp(payload.completedAt);
  const score = coerceOptionalNumber(payload.score);
  const metrics = mapCombinationFieldRecord(payload.metrics ?? {});
  const summary = mapCombinationFieldRecord(payload.summary ?? {});
  const horizons = mapCombinationHorizonRecord(payload.horizons ?? {});
  const parameters = parseCombinationParameters(
    payload.parameters ?? payload.parametersJson ?? {}
  );
  return {
    taskId,
    jobId,
    combinationIndex,
    feature,
    completedAt,
    score,
    metrics,
    summary,
    horizons,
    parameters,
  };
};

const ensureCombinationIndexes = (
  entries: OptimizerPlanCombinationAggregateEntry[],
  offset: number
): OptimizerPlanCombinationAggregateEntry[] => {
  if (!Array.isArray(entries) || entries.length === 0) {
    return entries;
  }
  const baseIndex = Number.isFinite(offset) ? Math.max(0, Math.trunc(offset)) : 0;
  let requiresNormalization = false;
  for (const entry of entries) {
    if (entry.combinationIndex == null) {
      requiresNormalization = true;
      break;
    }
  }
  if (!requiresNormalization) {
    return entries;
  }
  return entries.map((entry, index) =>
    entry.combinationIndex == null
      ? { ...entry, combinationIndex: baseIndex + index + 1 }
      : entry
  );
};

const mapCombinationEntries = (
  entries: OptimizerPlanCombinationEntryPayload[] | null | undefined
): OptimizerPlanCombinationAggregateEntry[] => {
  if (!Array.isArray(entries)) {
    return [];
  }
  return entries.map((entry) => mapPlanCombinationEntry(entry ?? {}));
};

const mapHorizonFieldMap = (value: unknown): Record<string, string[]> => {
  if (!value || typeof value !== 'object') {
    return {};
  }
  const result: Record<string, string[]> = {};
  for (const [horizon, fields] of Object.entries(value)) {
    if (typeof horizon !== 'string' || !horizon) {
      continue;
    }
    const normalizedFields = normalizeStringArray(fields);
    if (normalizedFields.length > 0) {
      result[horizon] = normalizedFields;
    }
  }
  return result;
};

const mapPlanCombinationAggregate = (
  payload: OptimizerPlanCombinationListResponsePayload
): OptimizerPlanCombinationAggregate => {
  const planId = normalizeString(payload.planId) ?? 'unknown-plan';
  const total = Math.max(0, Math.trunc(toNumber(payload.total, 0)));
  const offset = Math.max(0, Math.trunc(toNumber(payload.offset, 0)));
  const limit = Math.max(1, Math.trunc(toNumber(payload.limit, 1)));
  const sortBy = normalizeString(payload.sortBy) ?? 'score';
  const sortOrder = normalizeString(payload.sortOrder) === 'asc' ? 'asc' : 'desc';
  const metrics = normalizeStringArray(payload.metrics ?? []);
  const summaryFields = normalizeStringArray(payload.summaryFields ?? []);
  const horizonFields = mapHorizonFieldMap(payload.horizonFields ?? {});
  const entries = ensureCombinationIndexes(mapCombinationEntries(payload.entries ?? []), offset);
  return {
    planId,
    total,
    offset,
    limit,
    sortBy,
    sortOrder,
    metrics,
    summaryFields,
    horizonFields,
    entries,
  };
};

const mapGroupRankings = (value: unknown): OptimizerParameterGroupRankings => {
  if (!value || typeof value !== 'object') {
    return { sharpeRatio: null, totalReturn: null, maxDrawdown: null };
  }
  const record = value as Record<string, unknown>;
  return {
    sharpeRatio: toOptionalNumber(record.sharpe_ratio ?? record.sharpeRatio),
    totalReturn: toOptionalNumber(record.total_return ?? record.totalReturn),
    maxDrawdown: toOptionalNumber(record.max_drawdown ?? record.maxDrawdown)
  };
};

const mapParameterGroupPayload = (payload: OptimizerParameterGroupPayload): OptimizerParameterGroup => {
  const planDetails = payload.plan ?? null;
  const planId = extractPlanIdentifier(planDetails) ?? normalizeString(payload.plan_id) ?? 'unknown-plan';
  const symbol = normalizeString(payload.symbol)?.toUpperCase() ?? 'UNKNOWN';
  const horizon = normalizeString(payload.horizon) ?? 'overall';
  const planName =
    normalizeString(payload.plan_name ?? (planDetails && (planDetails as { name?: unknown }).name)) ??
    '未命名计划';
  const metrics = mapMetricSet(payload.metrics ?? {}, Number.NaN);
  const rankings = mapGroupRankings(payload.rankings);
  return {
    planId,
    planName,
    symbol,
    horizon,
    metrics,
    rankings
  };
};

export const serializePlanMutation = (params: OptimizerPlanMutationParams): Record<string, unknown> => {
  const payload: Record<string, unknown> = {};
  if (params.name !== undefined) {
    payload.name = params.name;
  }
  if (params.symbol !== undefined) {
    payload.symbol = params.symbol;
  }
  if (params.algorithm !== undefined) {
    payload.algorithm = params.algorithm;
  }
  if (params.baseMetrics !== undefined) {
    payload.base_metrics = params.baseMetrics;
  }
  if (params.featureMetrics !== undefined) {
    payload.feature_metrics = params.featureMetrics;
  }
  if (params.parameters !== undefined) {
    const parameterPayload: Record<string, unknown> = {};
    if (params.parameters.base !== undefined) {
      parameterPayload.base = params.parameters.base;
    }
    if (params.parameters.features !== undefined) {
      parameterPayload.features = params.parameters.features;
    }
    payload.parameters = parameterPayload;
  }
  if (params.startDate !== undefined) {
    payload.start_date = params.startDate;
  }
  if (params.endDate !== undefined) {
    payload.end_date = params.endDate;
  }
  if (params.frequencyMinutes !== undefined) {
    payload.frequency_minutes = params.frequencyMinutes;
  }
  if (params.iterations !== undefined) {
    payload.iterations = params.iterations;
  }
  return payload;
};

const sortJobsByUpdatedAt = (jobs: OptimizerJobItem[]): OptimizerJobItem[] => {
  return [...jobs].sort((a, b) => new Date(b.updatedAt).getTime() - new Date(a.updatedAt).getTime());
};

export const listOptimizerJobs = async (token: string): Promise<OptimizerJobItem[]> => {
  const response = await requestJson<OptimizerJobListResponse>('/optimizer/tasks', token);
  return sortJobsByUpdatedAt(mapJobList(response.items));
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
  const canonicalJobId =
    normalizeString(response.id) ??
    normalizeString(response.legacy_job_id) ??
    normalizeString(response.job_id) ??
    jobId;
  const legacyJobId =
    normalizeString(response.legacy_job_id) ?? normalizeString(response.job_id) ?? null;
  const planIdCandidate = response.plan_id ?? extractPlanIdentifier(response.plan);
  const planId = resolvePlanId(planIdCandidate, {}, canonicalJobId, response.plan);
  return {
    jobId: canonicalJobId,
    legacyJobId,
    planId,
    status,
    result,
    error: response.error ?? null
  };
};

export const mapOptimizerJobPayload = mapJobPayload;
export const mapOptimizerJobResultPayload = mapResult;
export const mapOptimizerPlanPayload = mapPlanPayload;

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

export const fetchOptimizerDomSymbols = async (token: string): Promise<string[]> => {
  const response = await requestJson<OptimizerDomSymbolsResponse>('/optimizer/dom/symbols', token);
  return normalizeSymbolList(response.symbols ?? []);
};

export interface FetchOptimizerDomCoverageBatchParams {
  symbols?: string[];
  limit?: number;
}

export const fetchOptimizerDomCoverageBatch = async (
  token: string,
  params: FetchOptimizerDomCoverageBatchParams = {}
): Promise<OptimizerDomCoverageOverview[]> => {
  const searchParams = new URLSearchParams();
  if (typeof params.limit === 'number' && Number.isFinite(params.limit)) {
    const normalizedLimit = Math.max(0, Math.trunc(params.limit));
    if (normalizedLimit > 0) {
      searchParams.set('limit', String(normalizedLimit));
    }
  }
  if (Array.isArray(params.symbols)) {
    for (const entry of params.symbols) {
      const normalized = normalizeString(entry)?.toUpperCase();
      if (!normalized) {
        continue;
      }
      searchParams.append('symbols', normalized);
    }
  }
  const query = searchParams.toString();
  const endpoint = query
    ? `/optimizer/dom/coverage/batch?${query}`
    : '/optimizer/dom/coverage/batch';
  const response = await requestJson<OptimizerDomCoverageBatchResponse>(endpoint, token);
  const errors = normalizeErrorRecord(response.errors ?? null);
  const rawItems = Array.isArray(response.items) ? response.items : [];
  const mapped: OptimizerDomCoverageOverview[] = [];
  for (const item of rawItems) {
    const symbol = normalizeString(item?.symbol)?.toUpperCase() ?? 'UNKNOWN';
    const error = errors[symbol] ?? null;
    if (error) {
      delete errors[symbol];
    }
    mapped.push(mapDomCoverageOverviewPayload(item ?? null, error));
  }

  const requestedSymbols = normalizeSymbolList(response.symbols ?? []);
  const seenSymbols = new Set(mapped.map((entry) => entry.symbol));
  for (const symbol of requestedSymbols) {
    if (seenSymbols.has(symbol)) {
      continue;
    }
    const error = errors[symbol] ?? null;
    if (error) {
      delete errors[symbol];
    }
    mapped.push(createDomCoveragePlaceholder(symbol, error ? 'error' : 'missing', error));
    seenSymbols.add(symbol);
  }

  for (const [symbol, message] of Object.entries(errors)) {
    if (seenSymbols.has(symbol)) {
      continue;
    }
    mapped.push(createDomCoveragePlaceholder(symbol, 'error', message));
    seenSymbols.add(symbol);
  }

  return mapped.sort((left, right) => left.symbol.localeCompare(right.symbol));
};

export const fetchOptimizerMetadata = async (token: string): Promise<OptimizerMetadata> => {
  const response = await requestJson<OptimizerMetadataPayload>('/optimizer/metadata', token);
  const record = normalizeRecord(response ?? {});
  const algorithmsSource = record['algorithms'] ?? record['algorithm_list'] ?? record['available_algorithms'];
  const baseSource = record['base_metrics'] ?? record['baseMetrics'] ?? record['base'];
  const featureSource = record['feature_metrics'] ?? record['featureMetrics'] ?? record['features'];
  const defaultsRecord = normalizeRecord(record['defaults']);
  const defaults: OptimizerMetadataDefaults = { ...defaultsRecord };
  const rawFrequency =
    defaultsRecord['frequency_minutes'] !== undefined
      ? defaultsRecord['frequency_minutes']
      : defaultsRecord['frequencyMinutes'];
  if (rawFrequency !== undefined) {
    const parsedFrequency = toNullableNumber(rawFrequency);
    defaults.frequency_minutes = parsedFrequency;
  }
  return {
    algorithms: normalizeStringArray(algorithmsSource ?? []),
    baseMetrics: normalizeStringArray(baseSource ?? []),
    featureMetrics: normalizeStringArray(featureSource ?? []),
    defaults
  };
};

export const fetchOptimizerPlanDataRange = async (
  token: string,
  symbol: string
): Promise<OptimizerPlanDataRange | null> => {
  const trimmed = symbol.trim();
  if (!trimmed) {
    return null;
  }
  const params = new URLSearchParams({ symbol: trimmed });
  const response = await requestJson<OptimizerPlanDataRangePayload>(
    `/optimizer/plans/data-range?${params.toString()}`,
    token
  );
  const record = normalizeRecord(response ?? {});
  const start = normalizeString(record['start_date'] ?? record['startDate']);
  const end = normalizeString(record['end_date'] ?? record['endDate']);
  return {
    startDate: start,
    endDate: end
  };
};

export const listOptimizerPlans = async (token: string): Promise<OptimizerPlan[]> => {
  const response = await requestJson<OptimizerPlanListResponsePayload>('/optimizer/plans', token);
  const plans = Array.isArray(response.plans) ? response.plans : [];
  return plans.map((item) => mapPlanPayload(item ?? {}));
};

export const listOptimizerParameterGroups = async (
  token: string
): Promise<OptimizerParameterGroup[]> => {
  const response = await requestJson<OptimizerParameterGroupListResponse>('/optimize/parameter-groups', token);
  const groups = response.groups;
  if (!groups) {
    return [];
  }
  if (Array.isArray(groups)) {
    return groups.map((item) => mapParameterGroupPayload((item ?? {}) as OptimizerParameterGroupPayload));
  }
  if (typeof groups === 'object') {
    const record = groups as Record<string, unknown>;
    const flattened = Object.values(record).flatMap((value) => {
      if (!Array.isArray(value)) {
        return [];
      }
      return value.map((item) => (item ?? {}) as OptimizerParameterGroupPayload);
    });
    return flattened.map((item) => mapParameterGroupPayload(item));
  }
  return [];
};

export const createOptimizerPlan = async (
  token: string,
  params: OptimizerPlanMutationParams
): Promise<OptimizerPlan> => {
  const response = await requestJson<OptimizerPlanResponsePayload>(
    '/optimizer/plans',
    token,
    {
      method: 'POST',
      body: JSON.stringify(serializePlanMutation(params))
    }
  );
  if (!response.plan) {
    throw new OptimizerApiError('优化器服务未返回计划信息');
  }
  return mapPlanPayload(response.plan);
};

export const updateOptimizerPlan = async (
  token: string,
  planId: string,
  params: OptimizerPlanMutationParams
): Promise<OptimizerPlan> => {
  const response = await requestJson<OptimizerPlanResponsePayload>(
    `/optimizer/plans/${encodeURIComponent(planId)}`,
    token,
    {
      method: 'PATCH',
      body: JSON.stringify(serializePlanMutation(params))
    }
  );
  if (!response.plan) {
    throw new OptimizerApiError('优化器服务未返回计划信息');
  }
  return mapPlanPayload(response.plan);
};

export const deleteOptimizerPlan = async (token: string, planId: string): Promise<boolean> => {
  const response = await requestJson<{ deleted?: boolean }>(
    `/optimizer/plans/${encodeURIComponent(planId)}`,
    token,
    { method: 'DELETE' }
  );
  if (typeof response.deleted !== 'boolean') {
    throw new OptimizerApiError('优化器服务未确认计划删除状态');
  }
  return response.deleted;
};

export const startOptimizerPlan = async (token: string, planId: string): Promise<OptimizerPlan> => {
  const response = await requestJson<OptimizerPlanResponsePayload>(
    `/optimizer/plans/${encodeURIComponent(planId)}/start`,
    token,
    { method: 'POST' }
  );
  if (!response.plan) {
    throw new OptimizerApiError('优化器服务未返回计划信息');
  }
  return mapPlanPayload(response.plan);
};

export const stopOptimizerPlan = async (token: string, planId: string): Promise<OptimizerPlan> => {
  const response = await requestJson<OptimizerPlanResponsePayload>(
    `/optimizer/plans/${encodeURIComponent(planId)}/stop`,
    token,
    { method: 'POST' }
  );
  if (!response.plan) {
    throw new OptimizerApiError('优化器服务未返回计划信息');
  }
  return mapPlanPayload(response.plan);
};

export const runOptimizerPlan = async (token: string, planId: string): Promise<OptimizerPlanRunResult> => {
  const response = await requestJson<OptimizerPlanRunResponsePayload>(
    `/optimizer/plans/${encodeURIComponent(planId)}/run`,
    token,
    { method: 'POST' }
  );
  if (!response.plan || !response.report) {
    throw new OptimizerApiError('优化器服务未返回计划运行结果');
  }
  return {
    plan: mapPlanPayload(response.plan),
    report: mapPlanReportPayload(response.report)
  };
};

export const listOptimizerPlanReports = async (
  token: string,
  planId: string
): Promise<OptimizerPlanReport[]> => {
  const response = await requestJson<OptimizerPlanReportListResponsePayload>(
    `/optimizer/plans/${encodeURIComponent(planId)}/reports`,
    token
  );
  const reports = Array.isArray(response.reports) ? response.reports : [];
  return reports.map((item) => mapPlanReportPayload(item ?? {}));
};

export interface ListOptimizerPlanCombinationOptions {
  page?: number;
  pageSize?: number;
  offset?: number;
  limit?: number;
  sortKey?: string;
  sortOrder?: 'asc' | 'desc';
  signal?: AbortSignal;
}

export interface StreamedCombinationPageOptions {
  page?: number;
  pageSize?: number;
  offset?: number;
  limit?: number;
  sortBy?: string;
  order?: 'asc' | 'desc';
  chunk?: number;
  downloadId?: string | null;
  signal?: AbortSignal;
}

const buildCombinationQuery = (
  options: ListOptimizerPlanCombinationOptions
): URLSearchParams | null => {
  const params = new URLSearchParams();
  const limitCandidate =
    options.limit ?? (options.pageSize && Number.isFinite(options.pageSize) ? options.pageSize : undefined);
  if (limitCandidate !== undefined) {
    const normalized = Math.max(1, Math.trunc(limitCandidate));
    params.set('limit', String(normalized));
  }

  const offsetCandidate =
    options.offset ??
    (options.page !== undefined && options.pageSize
      ? (Math.max(1, Math.trunc(options.page)) - 1) * Math.max(1, Math.trunc(options.pageSize))
      : undefined);
  if (offsetCandidate !== undefined) {
    const normalized = Math.max(0, Math.trunc(offsetCandidate));
    params.set('offset', String(normalized));
  }

  if (options.sortKey) {
    params.set('sort_by', options.sortKey);
  }
  if (options.sortOrder) {
    params.set('sort_order', options.sortOrder);
  }

  return params.toString() ? params : null;
};

const buildStreamedCombinationQuery = (
  options: StreamedCombinationPageOptions
): URLSearchParams | null => {
  const params = new URLSearchParams();

  const limitCandidate =
    options.limit ??
    (options.pageSize && Number.isFinite(options.pageSize) ? Math.trunc(options.pageSize) : undefined);
  if (limitCandidate !== undefined) {
    const normalized = Math.max(1, Math.abs(limitCandidate));
    params.set('limit', String(normalized));
  }

  const offsetCandidate =
    options.offset ??
    (options.page !== undefined && options.pageSize
      ? (Math.max(1, Math.trunc(options.page)) - 1) * Math.max(1, Math.trunc(options.pageSize))
      : undefined);
  if (offsetCandidate !== undefined) {
    const normalized = Math.max(0, Math.trunc(offsetCandidate));
    params.set('offset', String(normalized));
  }

  if (options.sortBy) {
    params.set('sort_by', options.sortBy);
  }

  if (options.order) {
    params.set('order', options.order);
  }

  if (options.downloadId) {
    params.set('download_id', options.downloadId);
  }

  if (options.chunk !== undefined && options.chunk !== null) {
    params.set('chunk', String(options.chunk));
  }

  return params.toString() ? params : null;
};

export const listOptimizerPlanCombinations = async (
  token: string,
  planId: string,
  options: ListOptimizerPlanCombinationOptions = {}
): Promise<OptimizerPlanCombinationAggregate> => {
  const searchParams = buildCombinationQuery(options);
  const endpoint = searchParams
    ? `/optimizer/plans/${encodeURIComponent(planId)}/combinations?${searchParams.toString()}`
    : `/optimizer/plans/${encodeURIComponent(planId)}/combinations`;
  const response = await requestJson<OptimizerPlanCombinationListResponsePayload>(endpoint, token, {
    signal: options.signal
  });
  return mapPlanCombinationAggregate(response);
};

const toBoolean = (value: unknown): boolean | null => {
  if (typeof value === 'boolean') {
    return value;
  }
  if (typeof value === 'string') {
    const normalized = value.trim().toLowerCase();
    if (!normalized) {
      return null;
    }
    if (['true', '1', 'yes', 'accepted', 'ok', 'success'].includes(normalized)) {
      return true;
    }
    if (['false', '0', 'no', 'rejected', 'failed'].includes(normalized)) {
      return false;
    }
  }
  return null;
};

export const stopOptimizerTask = async (token: string, taskId: string): Promise<boolean> => {
  const response = await requestJson<StopOptimizerTaskResponsePayload>(
    `/optimizer/tasks/${encodeURIComponent(taskId)}/stop`,
    token,
    { method: 'POST' }
  );
  const accepted = toBoolean(response.accepted);
  if (accepted !== null) {
    return accepted;
  }
  const status = toBoolean(response.status);
  if (status !== null) {
    return status;
  }
  return true;
};

export const deleteOptimizerTask = async (token: string, taskId: string): Promise<boolean> => {
  const response = await requestJson<DeleteOptimizerTaskResponsePayload>(
    `/optimizer/tasks/${encodeURIComponent(taskId)}`,
    token,
    { method: 'DELETE' }
  );
  const deleted = toBoolean(response.deleted);
  if (deleted !== null) {
    return deleted;
  }
  const status = toBoolean(response.status);
  if (status !== null) {
    return status;
  }
  throw new OptimizerApiError('优化器服务未确认任务删除状态');
};

export const generateOptimizerStrategy = async (
  token: string,
  params: GenerateOptimizerStrategyParams
): Promise<GenerateOptimizerStrategyResult> => {
  const response = await requestJson<GenerateOptimizerStrategyResponsePayload>(
    '/optimizer/strategies',
    token,
    {
      method: 'POST',
      body: JSON.stringify({
        strategy_name: params.strategyName,
        plan_id: params.planId ?? null,
        task_id: params.taskId ?? null,
        base_parameters: params.baseParameters,
        feature_parameters: params.featureParameters
      })
    }
  );
  const filePath = typeof response.file_path === 'string' && response.file_path.trim()
    ? response.file_path
    : null;
  const strategyName = typeof response.strategy_name === 'string' && response.strategy_name.trim()
    ? response.strategy_name.trim()
    : params.strategyName;
  const status = typeof response.status === 'string' && response.status.trim()
    ? response.status.trim()
    : null;
  return { filePath, strategyName, status };
};

export const fetchStreamedCombinationsSample = async (
  token: string,
  uri: string,
  options: StreamedCombinationSampleOptions = {}
): Promise<OptimizerCombinationResult[]> => {
  const trimmed = uri.trim();
  if (!trimmed) {
    return [];
  }
  const url = new URL(resolveRequestUrl(trimmed));
  if (typeof options.limit === 'number' && Number.isFinite(options.limit)) {
    url.searchParams.set('limit', String(Math.max(1, Math.trunc(options.limit))));
  }
  if (options.chunk !== undefined && options.chunk !== null) {
    url.searchParams.set('chunk', String(options.chunk));
  }
  if (options.downloadId) {
    url.searchParams.set('download_id', options.downloadId);
  }
  const response = await fetch(url.toString(), {
    method: 'GET',
    headers: {
      Accept: 'application/json',
      Authorization: `Bearer ${token}`
    },
    signal: options.signal
  });
  if (response.status === 401) {
    throw new OptimizerApiError('认证信息无效，请重新登录后再试。', response.status);
  }
  if (!response.ok) {
    let detail = '获取组合样本失败';
    try {
      const payload = await response.json();
      if (payload && typeof payload === 'object' && typeof payload.detail === 'string') {
        detail = payload.detail;
      }
    } catch (error) {
      // ignore parsing errors
    }
    throw new OptimizerApiError(detail, response.status);
  }
  let data: unknown = null;
  try {
    data = await response.json();
  } catch (error) {
    data = null;
  }
  const combinations = extractCombinationArray(data);
  return combinations
    .map((entry, index) => mapCombinationEntry(entry, index + 1))
    .filter((entry): entry is OptimizerCombinationResult => Boolean(entry));
};

export const fetchStreamedCombinationsPage = async (
  token: string,
  uri: string,
  options: StreamedCombinationPageOptions = {}
): Promise<OptimizerPlanCombinationAggregate> => {
  const trimmed = uri.trim();
  if (!trimmed) {
    throw new OptimizerApiError('缺少可查询的组合数据地址');
  }
  const url = new URL(resolveRequestUrl(trimmed));
  const params = buildStreamedCombinationQuery(options);
  if (params) {
    params.forEach((value, key) => {
      url.searchParams.set(key, value);
    });
  }
  const response = await fetch(url.toString(), {
    method: 'GET',
    headers: {
      Accept: 'application/json',
      Authorization: `Bearer ${token}`
    },
    signal: options.signal
  });
  if (response.status === 401) {
    throw new OptimizerApiError('认证信息无效，请重新登录后再试。', response.status);
  }
  if (!response.ok) {
    let detail = '加载组合结果失败';
    try {
      const payload = await response.json();
      if (payload && typeof payload === 'object' && typeof payload.detail === 'string') {
        detail = payload.detail;
      }
    } catch (error) {
      try {
        const text = await response.text();
        if (text) {
          detail = text;
        }
      } catch (inner) {
        // ignore secondary parse errors
      }
    }
    throw new OptimizerApiError(detail, response.status);
  }
  let payload: unknown = null;
  try {
    payload = await response.json();
  } catch (error) {
    payload = null;
  }

  const hasEntriesArray =
    payload && typeof payload === 'object' && Array.isArray((payload as { entries?: unknown }).entries);
  if (hasEntriesArray) {
    return mapPlanCombinationAggregate((payload ?? {}) as OptimizerPlanCombinationListResponsePayload);
  }

  const record = (payload && typeof payload === 'object' ? payload : {}) as Record<string, unknown>;
  const total = Math.max(0, Math.trunc(toNumber(record['total'], 0)));
  const offset = Math.max(0, Math.trunc(toNumber(record['offset'], 0)));
  const limit = Math.max(1, Math.trunc(toNumber(record['limit'], 1)));
  const planId = normalizeString(record['planId']) ?? 'unknown-plan';
  const sortBy = normalizeString(record['sortBy']) ?? 'score';
  const sortOrder = normalizeString(record['sortOrder']) === 'asc' ? 'asc' : 'desc';
  const metrics = normalizeStringArray(record['metrics'] ?? []);
  const summaryFields = normalizeStringArray(record['summaryFields'] ?? []);
  const horizonFields = mapHorizonFieldMap(record['horizonFields']);

  const entries = ensureCombinationIndexes(
    extractCombinationArray(payload)
    .filter((entry): entry is Record<string, unknown> => Boolean(entry) && typeof entry === 'object')
    .map((entry) => mapPlanCombinationEntry(entry as OptimizerPlanCombinationEntryPayload)),
    offset
  );

  return {
    planId,
    total,
    offset,
    limit,
    sortBy,
    sortOrder,
    metrics,
    summaryFields,
    horizonFields,
    entries,
  };
};

export const downloadStreamedCombinationsDataset = async (
  token: string,
  uri: string,
  options: StreamedCombinationDownloadOptions
): Promise<StreamedCombinationDownloadResult> => {
  const trimmed = uri.trim();
  if (!trimmed) {
    throw new OptimizerApiError('缺少可下载的组合数据地址');
  }
  const url = new URL(resolveRequestUrl(trimmed));
  if (options.format) {
    url.searchParams.set('format', options.format);
  }
  if (options.chunk !== undefined && options.chunk !== null) {
    url.searchParams.set('chunk', String(options.chunk));
  }
  if (options.downloadId) {
    url.searchParams.set('download_id', options.downloadId);
  }
  const response = await fetch(url.toString(), {
    method: 'GET',
    headers: {
      Accept: options.format === 'csv' ? 'text/csv,application/octet-stream' : 'application/json,application/octet-stream',
      Authorization: `Bearer ${token}`
    },
    signal: options.signal
  });
  if (response.status === 401) {
    throw new OptimizerApiError('认证信息无效，请重新登录后再试。', response.status);
  }
  if (!response.ok) {
    let detail = '下载组合数据失败';
    try {
      const payload = await response.json();
      if (payload && typeof payload === 'object' && typeof payload.detail === 'string') {
        detail = payload.detail;
      }
    } catch (error) {
      try {
        const text = await response.text();
        if (text) {
          detail = text;
        }
      } catch (inner) {
        // ignore secondary parse errors
      }
    }
    throw new OptimizerApiError(detail, response.status);
  }
  const blob = await response.blob();
  const filename = parseContentDispositionFilename(response.headers.get('content-disposition'));
  const contentType = response.headers.get('content-type');
  return { blob, filename, contentType };
};

export const downloadOptimizerPlanDataset = async (
  token: string,
  reference: OptimizerPlanDownloadReference,
  options: StreamedCombinationDownloadOptions
): Promise<StreamedCombinationDownloadResult> => {
  if (!reference?.uri) {
    throw new OptimizerApiError('缺少可下载的组合数据地址');
  }
  const downloadOptions: StreamedCombinationDownloadOptions = {
    ...options,
    downloadId: reference.id ?? options.downloadId
  };
  return downloadStreamedCombinationsDataset(token, reference.uri, downloadOptions);
};
