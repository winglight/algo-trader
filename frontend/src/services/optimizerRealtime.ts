import type { AppDispatch } from '@store/index';
import {
  setOptimizerFallbackMode,
  setOptimizerJobs,
  updateOptimizerJob
} from '@store/slices/optimizerSlice';
import type { OptimizerJobItem, OptimizerJobStatus } from '@features/optimizer/types';
import {
  listOptimizerJobs,
  mapOptimizerJobResultPayload,
  type OptimizerJobResultPayload
} from './optimizerApi';
import { resolveWsUrl } from './config.js';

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
  job_id?: string;
  status?: string;
  progress?: number | string;
  strategy_id?: string;
  objective?: string;
  updated_at?: string;
  metadata?: Record<string, unknown> | null;
  parameter_space?: Record<string, unknown> | null;
  result?: OptimizerJobResultPayload | null;
  error?: string | null;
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

const toParameterSpaceOrUndefined = (value: unknown): Record<string, unknown[]> | undefined => {
  if (!value || typeof value !== 'object') {
    return undefined;
  }
  const result: Record<string, unknown[]> = {};
  for (const [key, entry] of Object.entries(value as Record<string, unknown>)) {
    if (Array.isArray(entry)) {
      result[key] = entry;
    } else if (entry !== undefined && entry !== null) {
      result[key] = [entry];
    }
  }
  return result;
};

export class OptimizerRealtimeClient {
  private readonly dispatch: AppDispatch;
  private readonly tokenProvider: () => string | null;
  private readonly pollIntervalMs: number;
  private websocket: WebSocket | null = null;
  private reconnectTimer: number | null = null;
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
    if (this.reconnectTimer) {
      window.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    this.stopPolling();
    if (this.websocket) {
      this.websocket.close();
      this.websocket = null;
    }
  }

  private openSocket() {
    const token = this.tokenProvider();
    if (!token) {
      this.dispatch(setOptimizerFallbackMode('http-polling'));
      this.startPolling();
      return;
    }

    const url = new URL(resolveWsUrl('/ws/events'));
    url.searchParams.set('token', token);
    const socket = new WebSocket(url.toString());
    this.websocket = socket;

    socket.onopen = () => {
      this.dispatch(setOptimizerFallbackMode('websocket'));
      this.stopPolling();
      this.send({ action: 'subscribe', topics: ['optimizer.progress', 'optimizer.result'] });
    };

    socket.onmessage = (event) => {
      this.handleMessage(event.data);
    };

    socket.onerror = () => {
      socket.close();
    };

    socket.onclose = () => {
      this.websocket = null;
      if (this.started) {
        this.scheduleReconnect();
      }
      this.dispatch(setOptimizerFallbackMode('http-polling'));
      this.startPolling();
    };
  }

  private scheduleReconnect() {
    if (this.reconnectTimer) {
      return;
    }
    this.reconnectTimer = window.setTimeout(() => {
      this.reconnectTimer = null;
      if (this.started) {
        this.openSocket();
      }
    }, 5000);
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
    const jobId = toStringOrUndefined(payload.job_id);
    if (!jobId) {
      return;
    }
    const changes: Partial<OptimizerJobItem> = {
      status: toStatus(payload.status),
      progress: toProgress(payload.progress),
      updatedAt: toStringOrUndefined(payload.updated_at) ?? new Date().toISOString(),
      strategyId: toStringOrUndefined(payload.strategy_id) ?? undefined,
      objective: toStringOrUndefined(payload.objective) ?? undefined,
      metadata: toRecordOrUndefined(payload.metadata),
      parameterSpace: toParameterSpaceOrUndefined(payload.parameter_space)
    };
    this.dispatch(updateOptimizerJob({ id: jobId, changes }));
  }

  private applyResult(payload: OptimizerEventPayload) {
    const jobId = toStringOrUndefined(payload.job_id);
    if (!jobId) {
      return;
    }
    const result = mapOptimizerJobResultPayload(payload.result ?? null);
    const changes: Partial<OptimizerJobItem> = {
      status: toStatus(payload.status),
      progress: toProgress(payload.progress ?? 1),
      updatedAt: toStringOrUndefined(payload.updated_at) ?? new Date().toISOString(),
      strategyId: toStringOrUndefined(payload.strategy_id) ?? undefined,
      objective: toStringOrUndefined(payload.objective) ?? undefined,
      metadata: toRecordOrUndefined(payload.metadata),
      parameterSpace: toParameterSpaceOrUndefined(payload.parameter_space),
      result,
      error: payload.error ?? null
    };
    this.dispatch(updateOptimizerJob({ id: jobId, changes }));
  }

  private send(message: Record<string, unknown>) {
    if (!this.websocket || this.websocket.readyState !== WebSocket.OPEN) {
      return;
    }
    this.websocket.send(JSON.stringify(message));
  }
}
