import { resolveRequestUrl } from './config.js';
import type {
  BacktestArtifactDescriptor,
  BacktestFormValues,
  BacktestHistoryPayload,
  BacktestRunLogEntry,
  BacktestRunStatus,
  BacktestRunSummary
} from '@features/backtest/types';

export interface BacktestRunPayload {
  id?: string;
  run_id?: string;
  name?: string;
  strategy_id?: string;
  strategyId?: string;
  symbol?: string;
  timeframe?: string;
  bar_size?: string;
  barSize?: string;
  status?: string;
  created_at?: string;
  createdAt?: string;
  updated_at?: string;
  updatedAt?: string;
  started_at?: string | null;
  startedAt?: string | null;
  completed_at?: string | null;
  completedAt?: string | null;
  duration_seconds?: number | null;
  durationSeconds?: number | null;
  metadata?: Record<string, unknown> | null;
}

export interface BacktestRunListResponse {
  runs?: BacktestRunPayload[];
  data?: BacktestRunPayload[];
  items?: BacktestRunPayload[];
}

export interface BacktestHistoryResponse {
  run?: BacktestRunPayload;
  logs?: Array<{
    id?: string;
    timestamp?: string;
    level?: string;
    message?: string;
    context?: Record<string, unknown> | null;
  }>;
  metrics?: Array<{
    metric?: string;
    timestamp?: string;
    value?: number;
  }>;
  account?: unknown;
  artifacts?: Array<{
    id?: string;
    name?: string;
    type?: string;
    size?: number;
    bytes?: number;
    created_at?: string;
    createdAt?: string;
    download_url?: string;
    downloadUrl?: string;
  }>;
}

const mapStatus = (value: string | undefined): BacktestRunStatus => {
  if (!value) {
    return 'pending';
  }
  const normalized = value.trim().toLowerCase();
  switch (normalized) {
    case 'pending':
    case 'waiting':
      return 'pending';
    case 'running':
    case 'in_progress':
      return 'running';
    case 'paused':
      return 'paused';
    case 'completed':
    case 'succeeded':
      return 'completed';
    case 'failed':
      return 'failed';
    case 'cancelled':
    case 'canceled':
      return 'cancelled';
    default:
      return 'pending';
  }
};

export const mapBacktestRunPayload = (payload: BacktestRunPayload): BacktestRunSummary => {
  const generateId = () =>
    typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
      ? crypto.randomUUID()
      : `backtest-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
  const id = payload.id ?? payload.run_id ?? generateId();
  const createdAt = payload.createdAt ?? payload.created_at ?? new Date().toISOString();
  const updatedAt = payload.updatedAt ?? payload.updated_at ?? createdAt;
  return {
    id,
    name: payload.name ?? id,
    strategyId: payload.strategyId ?? payload.strategy_id ?? 'unknown-strategy',
    symbol: payload.symbol ?? 'UNKNOWN',
    timeframe: payload.timeframe ?? payload.barSize ?? payload.bar_size ?? '1h',
    status: mapStatus(payload.status),
    createdAt,
    updatedAt,
    startedAt: payload.startedAt ?? payload.started_at ?? undefined,
    completedAt: payload.completedAt ?? payload.completed_at ?? undefined,
    durationSeconds: payload.durationSeconds ?? payload.duration_seconds ?? undefined,
    metadata: payload.metadata ?? undefined
  };
};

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
    throw new Error('BACKTEST_API_REQUEST_FAILED');
  }
  if (response.status === 204) {
    return {} as T;
  }
  const text = await response.text();
  if (!text) {
    throw new Error('BACKTEST_API_EMPTY_RESPONSE');
  }
  return JSON.parse(text) as T;
};

export const listBacktestRuns = async (token: string): Promise<BacktestRunSummary[]> => {
  const json = await requestJson<BacktestRunListResponse>('/backtests', token);
  const runs = json.runs ?? json.items ?? json.data ?? [];
  return runs.map(mapBacktestRunPayload);
};

export const deleteBacktestRun = async (token: string, runId: string): Promise<void> => {
  await requestJson<void>(`/backtests/${runId}`, token, {
    method: 'DELETE'
  });
};

export const createBacktestRun = async (
  token: string,
  payload: BacktestFormValues
): Promise<BacktestRunSummary> => {
  const json = await requestJson<BacktestRunPayload>(
    '/backtests',
    token,
    {
      method: 'POST',
      body: JSON.stringify(payload)
    }
  );
  return mapBacktestRunPayload(json);
};

export const fetchBacktestRun = async (token: string, runId: string): Promise<BacktestRunSummary> => {
  const json = await requestJson<BacktestRunPayload>(`/backtests/${runId}`, token);
  return mapBacktestRunPayload(json);
};

export const fetchBacktestHistory = async (
  token: string,
  runId: string
): Promise<BacktestHistoryPayload> => {
  // 后端未提供 /history 组合端点，这里组合 /backtests/{runId} 与 /backtests/{runId}/artifacts
  const runJson = await requestJson<BacktestRunPayload>(`/backtests/${runId}`, token);
  const run = mapBacktestRunPayload({ ...runJson, id: runId });
  const artifactsJson = await requestJson<{ run_id: string; artifacts: Array<{
    path?: string;
    size?: number;
    modified_at?: string;
    content_type?: string;
    download_url?: string;
  }> }>(`/backtests/${runId}/artifacts`, token);
  const artifacts: BacktestArtifactDescriptor[] = (artifactsJson.artifacts ?? []).map((artifact, index) => {
    const id = (artifact.path ?? `${runId}-artifact-${index}`);
    const name = id.split('/').pop() ?? id;
    return {
      id,
      name,
      type: artifact.content_type ?? 'application/octet-stream',
      size: artifact.size ?? undefined,
      createdAt: artifact.modified_at ?? new Date().toISOString(),
      downloadUrl: artifact.download_url ?? undefined
    };
  });
  return {
    run,
    logs: [],
    metrics: [],
    account: null,
    artifacts
  };
};

export const pauseBacktestRun = async (token: string, runId: string): Promise<BacktestRunSummary> => {
  const json = await requestJson<BacktestRunPayload>(`/backtests/${runId}`, token, {
    method: 'PATCH',
    body: JSON.stringify({ status: 'paused' })
  });
  return mapBacktestRunPayload({ ...json, id: runId });
};

export const resumeBacktestRun = async (token: string, runId: string): Promise<BacktestRunSummary> => {
  const json = await requestJson<BacktestRunPayload>(`/backtests/${runId}`, token, {
    method: 'PATCH',
    body: JSON.stringify({ status: 'running' })
  });
  return mapBacktestRunPayload({ ...json, id: runId });
};

export const cancelBacktestRun = async (token: string, runId: string): Promise<BacktestRunSummary> => {
  const json = await requestJson<BacktestRunPayload>(`/backtests/${runId}`, token, {
    method: 'PATCH',
    body: JSON.stringify({ status: 'cancelled' })
  });
  return mapBacktestRunPayload({ ...json, id: runId });
};

type ArtifactPayload = NonNullable<BacktestHistoryResponse['artifacts']>[number];

export const downloadBacktestArtifact = async (
  token: string,
  runId: string,
  artifactId: string
): Promise<BacktestArtifactDescriptor> => {
  const json = await requestJson<{ run_id: string; artifacts: Array<{
    path?: string;
    size?: number;
    modified_at?: string;
    content_type?: string;
    download_url?: string;
  }> }>(`/backtests/${runId}/artifacts`, token);
  const found = (json.artifacts ?? []).find((a) => a.path === artifactId || a.download_url?.includes(artifactId));
  const id = found?.path ?? artifactId;
  const name = id.split('/').pop() ?? id;
  return {
    id,
    name,
    type: found?.content_type ?? 'application/octet-stream',
    size: found?.size ?? undefined,
    createdAt: found?.modified_at ?? new Date().toISOString(),
    downloadUrl: found?.download_url ?? undefined
  };
};