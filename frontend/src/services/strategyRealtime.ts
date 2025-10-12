import type { AppDispatch, RootState } from '@store/index';
import {
  setStrategies,
  setStrategyFallbackMode,
  setStrategyMetrics,
  setStrategyPerformance,
  updateStrategyStatus
} from '@store/slices/strategiesSlice';
import type { StrategyItem } from '@features/dashboard/types';
import {
  getStrategyMetricsSnapshot,
  getStrategyPerformanceSnapshot,
  listStrategiesMapped,
  mapStrategyRecord,
  mapStrategyMetrics,
  type StrategyRecordPayload,
  type StrategyMetricsResponse
} from './strategyApi';
import { resolveWsUrl } from './config.js';

interface StrategyRealtimeClientOptions {
  dispatch: AppDispatch;
  tokenProvider: () => string | null;
  stateProvider: () => RootState;
  pollIntervalMs?: number;
}

interface WebSocketEnvelope {
  type?: string;
  event?: string;
  payload?: unknown;
  timestamp?: string;
  topics?: string[];
  action?: string;
}

interface StrategyStatusEventPayload {
  strategy_id?: string;
  name?: string;
  title?: string;
  description?: string | null;
  enabled?: boolean;
  active?: boolean;
  state?: string | null;
  mode?: string | null;
  symbol?: string | null;
  instrument?: string | null;
  strategy_type?: string | null;
  template?: string | null;
  last_signal?: string | null;
  lastSignal?: string | null;
  windows?: Array<Record<string, unknown>> | null;
  parameters?: Array<Record<string, unknown>> | null;
  skip_weekends?: boolean | null;
  metrics?: Record<string, unknown> | null;
  metrics_updated_at?: string | null;
  updated_at?: string | null;
  return_rate?: number | string | null;
  performance?: Record<string, unknown> | null;
}

interface StrategyMetricEventPayload {
  strategy_id?: string;
  metrics?: Record<string, unknown> | null;
  period?: string | null;
  updated_at?: string | null;
}

const DEFAULT_POLL_INTERVAL = 20000;

export class StrategyRealtimeClient {
  private readonly dispatch: AppDispatch;
  private readonly tokenProvider: () => string | null;
  private readonly stateProvider: () => RootState;
  private readonly pollIntervalMs: number;
  private websocket: WebSocket | null = null;
  private reconnectTimer: number | null = null;
  private pollTimer: number | null = null;
  private pollingPromise: Promise<void> | null = null;
  private started = false;

  constructor(options: StrategyRealtimeClientOptions) {
    this.dispatch = options.dispatch;
    this.tokenProvider = options.tokenProvider;
    this.stateProvider = options.stateProvider;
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
      this.dispatch(setStrategyFallbackMode('http-polling'));
      this.startPolling();
      return;
    }

    const url = new URL(resolveWsUrl('/ws/events'));
    url.searchParams.set('token', token);
    const socket = new WebSocket(url.toString());
    this.websocket = socket;

    socket.onopen = () => {
      this.dispatch(setStrategyFallbackMode('websocket'));
      this.stopPolling();
      this.send({ action: 'subscribe', topics: ['strategy.status', 'strategy.metric'] });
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
      this.dispatch(setStrategyFallbackMode('http-polling'));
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

  private handleMessage(raw: string) {
    try {
      const payload: WebSocketEnvelope = JSON.parse(raw);
      if (payload.type === 'event' && payload.event) {
        this.handleEvent(payload.event, payload.payload);
      }
    } catch (error) {
      console.warn('无法解析策略推送：', raw, error);
    }
  }

  private handleEvent(event: string, payload: unknown) {
    if (event === 'strategy.status') {
      this.handleStatus(payload as StrategyStatusEventPayload | undefined);
      return;
    }
    if (event === 'strategy.metric') {
      this.handleMetric(payload as StrategyMetricEventPayload | undefined);
    }
  }

  private handleStatus(payload: StrategyStatusEventPayload | undefined) {
    if (!payload) {
      return;
    }
    const id = typeof payload.strategy_id === 'string' && payload.strategy_id
      ? payload.strategy_id
      : typeof payload.name === 'string'
        ? payload.name
        : null;
    if (!id) {
      return;
    }

    const state = this.stateProvider();
    const existing = state.strategies.items.find((item) => item.id === id);

    const windows = Array.isArray(payload.windows)
      ? payload.windows
      : existing?.schedule?.windows.map((window) => ({ start: window.start, end: window.end })) ?? null;

    const parameters = Array.isArray(payload.parameters)
      ? payload.parameters
      : existing?.parameters?.map((parameter) => ({
          name: parameter.name,
          label: parameter.label,
          value: parameter.value,
          type: parameter.type,
          description: parameter.description,
          default: parameter.defaultValue,
          options: parameter.options?.map((option) => ({ value: option.value, label: option.label })) ?? null,
          min: parameter.min,
          max: parameter.max,
          step: parameter.step
        })) ?? null;

    const record: StrategyRecordPayload = {
      name: id,
      title:
        typeof payload.title === 'string'
          ? payload.title
          : typeof payload.name === 'string'
            ? payload.name
            : existing?.name ?? id,
      description:
        typeof payload.description === 'string'
          ? payload.description
          : existing?.description ?? null,
      enabled:
        typeof payload.enabled === 'boolean'
          ? payload.enabled
          : existing?.enabled ?? true,
      active:
        typeof payload.active === 'boolean'
          ? payload.active
          : existing?.active ?? false,
      skip_weekends:
        typeof payload.skip_weekends === 'boolean'
          ? payload.skip_weekends
          : existing?.schedule?.skipWeekends ?? null,
      windows: windows as Array<Record<string, unknown>> | null,
      parameters: parameters as Array<Record<string, unknown>> | null,
      state: typeof payload.state === 'string' ? payload.state : null,
      mode: typeof payload.mode === 'string' ? payload.mode : existing?.mode ?? null,
      strategy_type:
        typeof payload.strategy_type === 'string'
          ? payload.strategy_type
          : existing?.templateId ?? null,
      template: typeof payload.template === 'string' ? payload.template : null,
      last_signal:
        typeof payload.last_signal === 'string'
          ? payload.last_signal
          : typeof payload.lastSignal === 'string'
            ? payload.lastSignal
            : existing?.lastSignal ?? null,
      symbol:
        typeof payload.symbol === 'string'
          ? payload.symbol
          : existing?.symbol ?? null,
      instrument: typeof payload.instrument === 'string' ? payload.instrument : null,
      updated_at:
        typeof payload.updated_at === 'string'
          ? payload.updated_at
          : existing?.lastUpdatedAt ?? new Date().toISOString(),
      metrics:
        payload.metrics && typeof payload.metrics === 'object'
          ? (payload.metrics as Record<string, unknown>)
          : existing?.metricsSnapshot?.metrics ?? null,
      metrics_updated_at:
        typeof payload.metrics_updated_at === 'string'
          ? payload.metrics_updated_at
          : existing?.metricsSnapshot?.updatedAt ?? null
    };

    const mapped = mapStrategyRecord(record);
    const returnRateCandidate =
      typeof payload.return_rate === 'number'
        ? payload.return_rate
        : typeof payload.return_rate === 'string'
          ? Number(payload.return_rate)
          : null;
    if (returnRateCandidate !== null && Number.isFinite(returnRateCandidate)) {
      mapped.returnRate = Number(returnRateCandidate);
    } else if (typeof payload.performance === 'object' && payload.performance) {
      const performanceReturn = (payload.performance as Record<string, unknown>).return_rate;
      if (typeof performanceReturn === 'number' && Number.isFinite(performanceReturn)) {
        mapped.returnRate = performanceReturn;
      }
    }

    const { id: mappedId, ...rest } = mapped;
    const targetId = mappedId || id;
    this.dispatch(updateStrategyStatus({ id: targetId, changes: rest as Partial<StrategyItem> }));
    if (mapped.metricsSnapshot) {
      this.dispatch(setStrategyMetrics({ id, metrics: mapped.metricsSnapshot }));
    }
  }

  private handleMetric(payload: StrategyMetricEventPayload | undefined) {
    if (!payload) {
      return;
    }
    const id = typeof payload.strategy_id === 'string' ? payload.strategy_id : null;
    if (!id) {
      return;
    }
    const metricsPayload: StrategyMetricsResponse = {
      metrics: payload.metrics ?? null,
      period: payload.period ?? null,
      updated_at: payload.updated_at ?? null
    };
    const metrics = mapStrategyMetrics(metricsPayload);
    if (metrics) {
      this.dispatch(setStrategyMetrics({ id, metrics }));
    }
  }

  private startPolling() {
    if (this.pollTimer || !this.started) {
      return;
    }
    this.dispatch(setStrategyFallbackMode('http-polling'));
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
      const strategies = await listStrategiesMapped(token);
      this.dispatch(setStrategies(strategies));
      const ids = strategies.map((strategy) => strategy.id);
      await Promise.all(
        ids.map(async (id) => {
          try {
            const metrics = await getStrategyMetricsSnapshot(token, { strategyId: id });
            if (metrics) {
              this.dispatch(setStrategyMetrics({ id, metrics }));
            }
          } catch (error) {
            console.warn('获取策略指标失败：', id, error);
          }
        })
      );
      const selectedId = this.stateProvider().strategies.selectedId;
      if (selectedId) {
        try {
          const { performance, metrics } = await getStrategyPerformanceSnapshot(token, {
            strategyId: selectedId,
            period: 'day',
            page: 1,
            pageSize: 50
          });
          this.dispatch(setStrategyPerformance({ id: selectedId, performance }));
          if (metrics) {
            this.dispatch(setStrategyMetrics({ id: selectedId, metrics }));
          }
        } catch (error) {
          console.warn('获取策略绩效失败：', selectedId, error);
        }
      }
    } catch (error) {
      console.warn('轮询策略列表失败：', error);
    }
  }

  private send(message: Record<string, unknown>) {
    if (!this.websocket || this.websocket.readyState !== WebSocket.OPEN) {
      return;
    }
    this.websocket.send(JSON.stringify(message));
  }
}
