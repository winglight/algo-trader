import type { AppDispatch } from '@store/index';
import {
  setOptimizerFallbackMode,
  setOptimizerJobs,
  updateOptimizerJob
} from '@store/slices/optimizerSlice';
import { logout } from '@store/slices/authSlice';
import type {
  OptimizerJobItem,
  OptimizerJobStatus,
  OptimizerParameterSpace
} from '@features/optimizer/types';
import {
  listOptimizerJobs,
  mapOptimizerJobResultPayload,
  type OptimizerJobResultPayload
} from './optimizerApi';
import {
  isAuthenticationFailureCloseEvent,
  subscribeWebSocket,
  type WebSocketSubscription
} from './websocketHub';

interface OptimizerRealtimeClientOptions {
  dispatch: AppDispatch;
  tokenProvider: () => string | null;
  pollIntervalMs?: number;
}

interface WebSocketEnvelope {
  type?: string;
  event?: string;
  payload?: unknown;
  action?: string;
  topics?: string[];
}

interface OptimizerEventPayload {
  id?: string;
  job_id?: string;
  legacy_job_id?: string | null;
  plan_id?: string | null;
  plan?: { id?: string | null; plan_id?: string | null; legacy_plan_id?: string | null } | null;
  status?: string;
  progress?: number | string;
  strategy_id?: string;
  objective?: string;
  updated_at?: string;
  metadata?: Record<string, unknown> | null;
  parameter_space?: unknown;
  result?: OptimizerJobResultPayload | null;
  error?: string | null;
  processed_combinations?: number | string;
  total_combinations?: number | string;
  eta_seconds?: number | string;
  processedCombinations?: number | string;
  totalCombinations?: number | string;
  etaSeconds?: number | string;
}

const DEFAULT_POLL_INTERVAL = 20000;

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

const toProgress = (value: unknown): number => {
  if (typeof value === 'number' && Number.isFinite(value)) {
    return Math.max(0, Math.min(1, value));
  }
  if (typeof value === 'string') {
    const parsed = Number.parseFloat(value);
    if (Number.isFinite(parsed)) {
      return Math.max(0, Math.min(1, parsed));
    }
  }
  return 0;
};

const toStringOrUndefined = (value: unknown): string | undefined => {
  return typeof value === 'string' && value ? value : undefined;
};

const toStringOrNull = (value: unknown): string | null | undefined => {
  if (value === null) {
    return null;
  }
  return toStringOrUndefined(value);
};

const toNullableNumber = (value: unknown): number | null => {
  if (typeof value === 'number' && Number.isFinite(value)) {
    return value;
  }
  if (typeof value === 'string') {
    const parsed = Number.parseFloat(value);
    if (Number.isFinite(parsed)) {
      return parsed;
    }
  }
  return null;
};

const toRecordOrUndefined = (value: unknown): Record<string, unknown> | undefined => {
  if (!value || typeof value !== 'object') {
    return undefined;
  }
  const record: Record<string, unknown> = {};
  for (const [key, entry] of Object.entries(value as Record<string, unknown>)) {
    record[key] = entry;
  }
  return record;
};

const extractPlanIdentifier = (value: unknown): string | undefined => {
  if (!value || typeof value !== 'object') {
    return undefined;
  }
  const record = value as Record<string, unknown>;
  return (
    toStringOrUndefined(record['id']) ??
    toStringOrUndefined(record['plan_id']) ??
    toStringOrUndefined(record['planId']) ??
    toStringOrUndefined(record['legacy_plan_id']) ??
    toStringOrUndefined(record['legacyPlanId'])
  );
};

const resolvePlanId = (
  planId: unknown,
  metadata: Record<string, unknown> | undefined,
  fallback: string,
  planDetails?: unknown
): string => {
  const direct = toStringOrUndefined(planId);
  if (direct) {
    return direct;
  }
  const nested = extractPlanIdentifier(planDetails);
  if (nested) {
    return nested;
  }
  if (metadata) {
    const metaPlan =
      toStringOrUndefined(metadata['plan_id']) ??
      toStringOrUndefined(metadata['planId']) ??
      toStringOrUndefined(metadata['legacy_plan_id']) ??
      toStringOrUndefined(metadata['legacyPlanId']);
    if (metaPlan) {
      return metaPlan;
    }
    const nestedPlan = metadata['plan'];
    if (nestedPlan && typeof nestedPlan === 'object') {
      const nestedId = extractPlanIdentifier(nestedPlan);
      if (nestedId) {
        return nestedId;
      }
    }
  }
  return fallback;
};

const resolveStrategyId = (
  strategyId: unknown,
  metadata: Record<string, unknown> | undefined
): string | undefined => {
  const direct = toStringOrUndefined(strategyId);
  if (direct) {
    return direct;
  }
  if (metadata) {
    const metadataStrategy =
      toStringOrUndefined(metadata['strategy_id']) ??
      toStringOrUndefined(metadata['strategyId']) ??
      toStringOrUndefined(metadata['legacy_strategy_id']) ??
      toStringOrUndefined(metadata['legacyStrategyId']);
    if (metadataStrategy) {
      return metadataStrategy;
    }
    const nestedStrategy = metadata['strategy'];
    if (nestedStrategy && typeof nestedStrategy === 'object') {
      const nestedId =
        toStringOrUndefined((nestedStrategy as { id?: unknown }).id) ??
        toStringOrUndefined((nestedStrategy as { legacy_strategy_id?: unknown }).legacy_strategy_id) ??
        toStringOrUndefined((nestedStrategy as { legacyStrategyId?: unknown }).legacyStrategyId);
      if (nestedId) {
        return nestedId;
      }
    }
  }
  return undefined;
};

const normalizeArray = (value: unknown): unknown[] => {
  if (Array.isArray(value)) {
    return value;
  }
  if (value === null || value === undefined) {
    return [];
  }
  return [value];
};

const toParameterSpaceOrUndefined = (
  value: unknown
): OptimizerParameterSpace | undefined => {
  if (!value || typeof value !== 'object') {
    return undefined;
  }
  const payload = value as Record<string, unknown>;
  const base: Record<string, unknown[]> = {};
  const features: Record<string, Record<string, unknown[]>> = {};
  if ('base' in payload || 'features' in payload) {
    if (payload.base && typeof payload.base === 'object') {
      for (const [key, entry] of Object.entries(payload.base as Record<string, unknown>)) {
        base[key] = normalizeArray(entry);
      }
    }
    if (payload.features && typeof payload.features === 'object') {
      for (const [feature, entries] of Object.entries(payload.features as Record<string, unknown>)) {
        if (entries && typeof entries === 'object') {
          const featureSpace: Record<string, unknown[]> = {};
          for (const [key, entry] of Object.entries(entries as Record<string, unknown>)) {
            featureSpace[key] = normalizeArray(entry);
          }
          features[feature] = featureSpace;
        }
      }
    }
    return { base, features };
  }
  for (const [key, entry] of Object.entries(payload)) {
    base[key] = normalizeArray(entry);
  }
  return { base, features };
};

export class OptimizerRealtimeClient {
  private readonly dispatch: AppDispatch;
  private readonly tokenProvider: () => string | null;
  private readonly pollIntervalMs: number;
  private socketHandle: WebSocketSubscription | null = null;
  private pollTimer: number | null = null;
  private pollingPromise: Promise<void> | null = null;
  private started = false;

  constructor(options: OptimizerRealtimeClientOptions) {
    this.dispatch = options.dispatch;
    this.tokenProvider = options.tokenProvider;
    this.pollIntervalMs = options.pollIntervalMs ?? DEFAULT_POLL_INTERVAL;
  }

  async connect() {
    if (this.started) {
      return;
    }
    this.started = true;
    this.openSocket();
  }

  async disconnect() {
    this.started = false;
    this.stopPolling();
    this.socketHandle?.dispose();
    this.socketHandle = null;
  }

  private openSocket() {
    const token = this.tokenProvider();
    if (!token) {
      this.dispatch(setOptimizerFallbackMode('http-polling'));
      this.startPolling();
      return;
    }
    this.socketHandle?.dispose();
    this.socketHandle = subscribeWebSocket({
      name: 'ws',
      tokenProvider: this.tokenProvider,
      onOpen: () => {
        this.dispatch(setOptimizerFallbackMode('websocket'));
        this.stopPolling();
        this.send({ action: 'subscribe', topics: ['optimizer.progress', 'optimizer.result'] });
      },
      onMessage: (data) => {
        this.handleMessage(data);
      },
      onError: () => {
        this.dispatch(setOptimizerFallbackMode('http-polling'));
      },
      onClose: (event) => {
        if (isAuthenticationFailureCloseEvent(event)) {
          this.dispatch(logout());
          return;
        }
        this.dispatch(setOptimizerFallbackMode('http-polling'));
        if (this.started) {
          this.startPolling();
        }
      }
    });
  }

  private startPolling() {
    if (this.pollTimer || !this.started) {
      return;
    }
    this.pollTimer = window.setInterval(() => {
      if (!this.pollingPromise) {
        this.pollingPromise = this.pollOnce().finally(() => {
          this.pollingPromise = null;
        });
      }
    }, this.pollIntervalMs);
    void this.pollOnce();
  }

  private stopPolling() {
    if (this.pollTimer) {
      window.clearInterval(this.pollTimer);
      this.pollTimer = null;
    }
  }

  private async pollOnce() {
    const token = this.tokenProvider();
    if (!token) {
      return;
    }
    try {
      const jobs = await listOptimizerJobs(token);
      this.dispatch(setOptimizerJobs(jobs));
    } catch (error) {
      console.warn('轮询优化任务失败：', error);
    }
  }

  private handleMessage(raw: string) {
    try {
      const envelope: WebSocketEnvelope = JSON.parse(raw);
      if (envelope.type === 'event' && envelope.event) {
        this.handleEvent(envelope.event, envelope.payload as OptimizerEventPayload | undefined);
      }
    } catch (error) {
      console.warn('解析优化器推送失败：', error);
    }
  }

  private handleEvent(event: string, payload?: OptimizerEventPayload) {
    if (!payload) {
      return;
    }
    if (event === 'optimizer.progress') {
      this.applyProgress(payload);
      return;
    }
    if (event === 'optimizer.result') {
      this.applyResult(payload);
      return;
    }
  }

  private applyProgress(payload: OptimizerEventPayload) {
    const jobId =
      toStringOrUndefined(payload.id) ??
      toStringOrUndefined(payload.legacy_job_id) ??
      toStringOrUndefined(payload.job_id);
    if (!jobId) {
      return;
    }
    const metadata = toRecordOrUndefined(payload.metadata);
    const legacyJobId = toStringOrNull(payload.legacy_job_id ?? payload.job_id);
    const planId = resolvePlanId(payload.plan_id, metadata, jobId, payload.plan);
    const changes: Partial<OptimizerJobItem> = {
      planId,
      status: toStatus(payload.status),
      progress: toProgress(payload.progress),
      updatedAt: toStringOrUndefined(payload.updated_at) ?? new Date().toISOString(),
      strategyId: resolveStrategyId(payload.strategy_id, metadata),
      objective: toStringOrUndefined(payload.objective) ?? undefined,
      metadata,
      parameterSpace: toParameterSpaceOrUndefined(payload.parameter_space)
    };
    const processedCombinations = toNullableNumber(
      payload.processed_combinations ?? payload.processedCombinations
    );
    const totalCombinations = toNullableNumber(
      payload.total_combinations ?? payload.totalCombinations
    );
    const etaSeconds = toNullableNumber(payload.eta_seconds ?? payload.etaSeconds);
    if (processedCombinations !== null) {
      changes.processedCombinations = processedCombinations;
    }
    if (totalCombinations !== null) {
      changes.totalCombinations = totalCombinations;
    }
    if (etaSeconds !== null) {
      changes.etaSeconds = Math.max(0, etaSeconds);
    }
    if (legacyJobId !== undefined) {
      changes.legacyJobId = legacyJobId;
    }
    this.dispatch(updateOptimizerJob({ id: jobId, changes }));
  }

  private applyResult(payload: OptimizerEventPayload) {
    const jobId =
      toStringOrUndefined(payload.id) ??
      toStringOrUndefined(payload.legacy_job_id) ??
      toStringOrUndefined(payload.job_id);
    if (!jobId) {
      return;
    }
    const metadata = toRecordOrUndefined(payload.metadata);
    const legacyJobId = toStringOrNull(payload.legacy_job_id ?? payload.job_id);
    const planId = resolvePlanId(payload.plan_id, metadata, jobId, payload.plan);
    const result = mapOptimizerJobResultPayload(payload.result ?? null);
    const changes: Partial<OptimizerJobItem> = {
      planId,
      status: toStatus(payload.status),
      progress: toProgress(payload.progress ?? 1),
      updatedAt: toStringOrUndefined(payload.updated_at) ?? new Date().toISOString(),
      strategyId: resolveStrategyId(payload.strategy_id, metadata),
      objective: toStringOrUndefined(payload.objective) ?? undefined,
      metadata,
      parameterSpace: toParameterSpaceOrUndefined(payload.parameter_space),
      result,
      error: payload.error ?? null
    };
    const processedCombinations = toNullableNumber(
      payload.processed_combinations ?? payload.processedCombinations
    );
    const totalCombinations = toNullableNumber(
      payload.total_combinations ?? payload.totalCombinations
    );
    const etaSeconds = toNullableNumber(payload.eta_seconds ?? payload.etaSeconds);
    if (processedCombinations !== null) {
      changes.processedCombinations = processedCombinations;
    }
    if (totalCombinations !== null) {
      changes.totalCombinations = totalCombinations;
    }
    if (etaSeconds !== null) {
      changes.etaSeconds = Math.max(0, etaSeconds);
    }
    if (legacyJobId !== undefined) {
      changes.legacyJobId = legacyJobId;
    }
    this.dispatch(updateOptimizerJob({ id: jobId, changes }));
  }

  private send(message: Record<string, unknown>) {
    this.socketHandle?.send(message);
  }
}
