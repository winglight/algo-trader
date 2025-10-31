import type { AppDispatch, RootState } from '@store/index';
import {
  setStrategies,
  setStrategyFallbackMode,
  setStrategyMetrics,
  setStrategyPerformance,
  setStrategyCandles,
  updateStrategyStatus,
  setRealtimeScannerChildren,
  setRealtimeScannerSelections
} from '@store/slices/strategiesSlice';
import { logout } from '@store/slices/authSlice';
import type {
  StrategyItem,
  StrategyParameterConfig,
  StrategyParameterOption,
  StrategyPerformanceSnapshot,
  StrategyScheduleWindow
} from '@features/dashboard/types';
import {
  getStrategyMetricsSnapshot,
  getStrategyPerformanceSnapshot,
  getStrategyCandlesSnapshot,
  listStrategiesMapped,
  mapStrategyRecord,
  mapStrategyMetrics,
  mapScannerChildren,
  mapScannerRuntimeState,
  mapScannerSelections,
  type StrategyRecordPayload,
  type StrategyMetricsResponse
} from './strategyApi';
import {
  isAuthenticationFailureCloseEvent,
  subscribeWebSocket,
  type WebSocketSubscription
} from './websocketHub';

interface StrategyRealtimeClientOptions {
  dispatch: AppDispatch;
  tokenProvider: () => string | null;
  stateProvider: () => RootState;
  pollIntervalMs?: number;
  dependencies?: Partial<StrategyRealtimeClientDependencies>;
}

interface StrategyRealtimeClientDependencies {
  subscribeWebSocket: typeof subscribeWebSocket;
  listStrategiesMapped: typeof listStrategiesMapped;
  getStrategyMetricsSnapshot: typeof getStrategyMetricsSnapshot;
  getStrategyPerformanceSnapshot: typeof getStrategyPerformanceSnapshot;
  getStrategyCandlesSnapshot: typeof getStrategyCandlesSnapshot;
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
  strategy_id?: string | number;
  id?: number | string;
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
  id?: string | number;
  strategy_id?: string | number;
  metrics?: Record<string, unknown> | null;
  period?: string | null;
  updated_at?: string | null;
  last_updated_at?: string | null;
}

const normalizeIdentifier = (
  ...candidates: Array<string | number | null | undefined>
): string | null => {
  for (const candidate of candidates) {
    if (typeof candidate === 'string') {
      const trimmed = candidate.trim();
      if (trimmed) {
        return trimmed;
      }
    }
    if (typeof candidate === 'number' && Number.isFinite(candidate)) {
      return String(candidate);
    }
  }
  return null;
};

// Narrow unknown values into acceptable identifier candidate types
const toIdCandidate = (value: unknown): string | number | null | undefined => {
  if (typeof value === 'string') {
    const trimmed = value.trim();
    return trimmed || null;
  }
  if (typeof value === 'number' && Number.isFinite(value)) {
    return value;
  }
  return value == null ? null : undefined;
};

const DEFAULT_POLL_INTERVAL = 20000;

const timerHost: Pick<typeof globalThis, 'setInterval' | 'clearInterval'> =
  typeof window !== 'undefined' ? window : globalThis;

const pickPerformanceSnapshot = (
  performanceByPeriod: Record<string, StrategyPerformanceSnapshot | null> | undefined,
  fallbackPeriod = 'day'
): { period: string; snapshot: StrategyPerformanceSnapshot | null } => {
  if (!performanceByPeriod) {
    return { period: fallbackPeriod, snapshot: null };
  }
  if (Object.prototype.hasOwnProperty.call(performanceByPeriod, fallbackPeriod)) {
    return { period: fallbackPeriod, snapshot: performanceByPeriod[fallbackPeriod] ?? null };
  }
  const [firstPeriod] = Object.keys(performanceByPeriod);
  if (firstPeriod) {
    return { period: firstPeriod, snapshot: performanceByPeriod[firstPeriod] ?? null };
  }
  return { period: fallbackPeriod, snapshot: null };
};

export class StrategyRealtimeClient {
  private readonly dispatch: AppDispatch;
  private readonly tokenProvider: () => string | null;
  private readonly stateProvider: () => RootState;
  private readonly pollIntervalMs: number;
  private readonly dependencies: StrategyRealtimeClientDependencies;
  private socketHandle: WebSocketSubscription | null = null;
  private pollTimer: ReturnType<typeof setInterval> | null = null;
  private pollingPromise: Promise<void> | null = null;
  private started = false;
  private metricsRefreshPromises = new Map<string, Promise<void>>();
  private detailRefreshPromises = new Map<string, Promise<void>>();

  constructor(options: StrategyRealtimeClientOptions) {
    this.dispatch = options.dispatch;
    this.tokenProvider = options.tokenProvider;
    this.stateProvider = options.stateProvider;
    this.pollIntervalMs = options.pollIntervalMs ?? DEFAULT_POLL_INTERVAL;
    const defaultDependencies: StrategyRealtimeClientDependencies = {
      subscribeWebSocket,
      listStrategiesMapped,
      getStrategyMetricsSnapshot,
      getStrategyPerformanceSnapshot,
      getStrategyCandlesSnapshot
    };
    this.dependencies = { ...defaultDependencies, ...options.dependencies };
  }

  async connect() {
    if (this.started) {
      return;
    }
    this.started = true;
    this.openSocket();
    await this.prefetchInitialMetrics();
  }

  async disconnect() {
    this.started = false;
    this.stopPolling();
    this.socketHandle?.dispose();
    this.socketHandle = null;
    this.metricsRefreshPromises.clear();
    this.detailRefreshPromises.clear();
  }

  private openSocket() {
    const token = this.tokenProvider();
    if (!token) {
      this.dispatch(setStrategyFallbackMode('http-polling'));
      this.startPolling();
      return;
    }
    this.socketHandle?.dispose();
    this.socketHandle = this.dependencies.subscribeWebSocket({
      name: 'ws',
      tokenProvider: this.tokenProvider,
      onOpen: () => {
        this.dispatch(setStrategyFallbackMode('websocket'));
        this.stopPolling();
        this.send({ action: 'subscribe', topics: ['strategy.status', 'strategy.metric', 'scanner_children', 'scanner_results'] });
      },
      onMessage: (data) => {
        this.handleMessage(data);
      },
      onError: () => {
        this.dispatch(setStrategyFallbackMode('http-polling'));
      },
      onClose: (event) => {
        if (isAuthenticationFailureCloseEvent(event)) {
          this.dispatch(logout());
          return;
        }
        this.dispatch(setStrategyFallbackMode('http-polling'));
        if (this.started) {
          this.startPolling();
        }
      }
    });
  }

  private async prefetchInitialMetrics() {
    if (!this.started) {
      return;
    }
    const token = this.tokenProvider();
    if (!token) {
      return;
    }
    const state = this.stateProvider();
    for (const item of state.strategies.items) {
      const id = item.id;
      if (!id) {
        continue;
      }
      const snapshot = state.strategies.metrics[id];
      if (
        snapshot?.period === 'day' &&
        snapshot.metrics &&
        Object.keys(snapshot.metrics).length > 0
      ) {
        continue;
      }
      this.queueMetricsRefresh(id);
    }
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
      return;
    }
    if (event === 'scanner_children') {
      this.handleScannerChildren(payload);
      return;
    }
    if (event === 'scanner_results') {
      this.handleScannerResults(payload);
      return;
    }
  }

  private handleStatus(payload: StrategyStatusEventPayload | undefined) {
    if (!payload) {
      return;
    }
    const incomingId = normalizeIdentifier(payload.id);
    const legacyId = normalizeIdentifier(payload.strategy_id);
    const explicitName =
      typeof payload.name === 'string' && payload.name.trim()
        ? payload.name.trim()
        : null;
    const state = this.stateProvider();
    const existingByIncomingId = incomingId
      ? state.strategies.items.find((item) => item.id === incomingId)
      : undefined;
    const existingByLegacy = legacyId
      ? state.strategies.items.find((item) => item.id === legacyId)
      : undefined;
    const existingByName = explicitName
      ? state.strategies.items.find(
          (item) => item.id === explicitName || item.name === explicitName
        )
      : undefined;
    const existing = existingByIncomingId ?? existingByLegacy ?? existingByName;
    const id = incomingId ?? legacyId ?? existing?.id ?? explicitName;
    if (!id) {
      return;
    }

    const fallbackWindows =
      existing?.schedule?.windows?.map((window: StrategyScheduleWindow) => ({
        start: window.start,
        end: window.end
      })) ?? null;
    const windows = Array.isArray(payload.windows) ? payload.windows : fallbackWindows;

    const fallbackParameters =
      existing?.parameters?.map((parameter: StrategyParameterConfig) => ({
        name: parameter.name,
        label: parameter.label,
        value: parameter.value,
        type: parameter.type,
        description: parameter.description,
        default: parameter.defaultValue,
        options: (() => {
          const optionEntries = parameter.options ?? null;
          if (optionEntries && optionEntries.length > 0) {
            return optionEntries.map((option: StrategyParameterOption) => ({
              value: option.value,
              label: option.label
            }));
          }
          return null;
        })(),
        min: parameter.min,
        max: parameter.max,
        step: parameter.step
      })) ?? null;
    const parameters = Array.isArray(payload.parameters) ? payload.parameters : fallbackParameters;

    const record: StrategyRecordPayload = {
      id: incomingId ?? legacyId ?? id,
      strategy_id: legacyId ?? null,
      name: explicitName ?? existing?.name ?? id,
      title:
        typeof payload.title === 'string' && payload.title.trim()
          ? payload.title.trim()
          : existing?.name ?? explicitName ?? id,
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
    const updates: Partial<StrategyItem> = { ...rest };
    const hasPerformancePayload =
      payload.performance && typeof payload.performance === 'object';
    if (!hasPerformancePayload) {
      delete updates.performanceSnapshot;
    }
    const hasMetricsPayload = payload.metrics && typeof payload.metrics === 'object';
    if (!hasMetricsPayload) {
      delete updates.metricsSnapshot;
    }
    this.dispatch(updateStrategyStatus({ id: targetId, changes: updates }));
    if (mapped.metricsSnapshot) {
      this.dispatch(setStrategyMetrics({ id: targetId, metrics: mapped.metricsSnapshot }));
    }
    this.queueMetricsRefresh(targetId);
    this.queueDetailRefresh(targetId);
  }

  private handleScannerChildren(payload: unknown) {
    if (!payload || typeof payload !== 'object') {
      return;
    }
    const record = payload as Record<string, unknown>;
    const id = normalizeIdentifier(toIdCandidate(record['id']), toIdCandidate(record['strategy_id']));
    if (!id) {
      return;
    }
    try {
      const rawChildren = record['children'];
      const childrenInput = Array.isArray(rawChildren) ? rawChildren : [];
      const children = mapScannerChildren(childrenInput) ?? [];
      const parent =
        typeof record['parent'] === 'object' && record['parent'] !== null
          ? (record['parent'] as Record<string, unknown>)
          : null;
      const refreshedAtRaw = (record['refreshed_at'] ?? record['refreshedAt']);
      const refreshedAt = typeof refreshedAtRaw === 'string' ? refreshedAtRaw : null;
      const totalRaw = record['total'];
      const total = typeof totalRaw === 'number' && Number.isFinite(totalRaw) ? totalRaw : children.length;
      this.dispatch(
        setRealtimeScannerChildren({ id, children, parent, refreshedAt, total })
      );
    } catch (error) {
      console.warn('处理 scanner_children 事件失败：', error);
    }
  }

  private handleScannerResults(payload: unknown) {
    if (!payload || typeof payload !== 'object') {
      return;
    }
    const record = payload as Record<string, unknown>;
    const id = normalizeIdentifier(toIdCandidate(record['id']), toIdCandidate(record['strategy_id']));
    if (!id) {
      return;
    }
    try {
      const runtimeInput =
        (typeof record['runtime'] === 'object' && record['runtime'] !== null
          ? (record['runtime'] as Record<string, unknown>)
          : null) ??
        (typeof record['scanner'] === 'object' && record['scanner'] !== null
          ? (record['scanner'] as Record<string, unknown>)
          : null);
      const runtime = mapScannerRuntimeState(runtimeInput);
      const rawSelections = record['selections'];
      const selectionsInput = Array.isArray(rawSelections)
        ? rawSelections
        : runtime?.selections && Array.isArray(runtime.selections)
          ? runtime.selections
          : [];
      const selections = mapScannerSelections(selectionsInput) ?? (runtime?.selections ?? []);
      const refreshedAtRaw = (record['refreshed_at'] ?? record['refreshedAt']);
      const refreshedAt = typeof refreshedAtRaw === 'string' ? refreshedAtRaw : null;
      this.dispatch(
        setRealtimeScannerSelections({ id, runtime, selections, refreshedAt })
      );
    } catch (error) {
      console.warn('处理 scanner_results 事件失败：', error);
    }
  }

  private handleMetric(payload: StrategyMetricEventPayload | undefined) {
    if (!payload) {
      return;
    }
    const incomingId = normalizeIdentifier(payload.id);
    const legacyId = normalizeIdentifier(payload.strategy_id);
    const state = this.stateProvider();
    const existingByIncomingId = incomingId
      ? state.strategies.items.find((item) => item.id === incomingId)
      : undefined;
    const existingByLegacy = legacyId
      ? state.strategies.items.find((item) => item.id === legacyId)
      : undefined;
    const existing = existingByIncomingId ?? existingByLegacy;
    const id = incomingId ?? existing?.id ?? legacyId;
    if (!id) {
      return;
    }
    const metricsPayload: StrategyMetricsResponse = {
      metrics: payload.metrics ?? null,
      period: payload.period ?? null,
      updated_at: payload.updated_at ?? null,
      last_updated_at: payload.last_updated_at ?? null
    };
    const metrics = mapStrategyMetrics(metricsPayload);
    if (metrics) {
      this.dispatch(setStrategyMetrics({ id, metrics }));
    }
    this.queueDetailRefresh(id);
  }

  private queueMetricsRefresh(id: string, period: string = 'day') {
    if (!this.started || this.metricsRefreshPromises.has(id)) {
      return;
    }
    const refreshPromise = this.refreshMetrics(id, period).finally(() => {
      if (this.metricsRefreshPromises.get(id) === refreshPromise) {
        this.metricsRefreshPromises.delete(id);
      }
    });
    this.metricsRefreshPromises.set(id, refreshPromise);
  }

  private async refreshMetrics(id: string, period: string) {
    const token = this.tokenProvider();
    if (!token) {
      return;
    }
    try {
      const metrics = await this.dependencies.getStrategyMetricsSnapshot(token, {
        strategyId: id,
        period
      });
      if (metrics) {
        this.dispatch(setStrategyMetrics({ id, metrics }));
      }
    } catch (error) {
      console.warn('刷新策略指标失败：', id, error);
    }
  }

  private startPolling() {
    if (this.pollTimer || !this.started) {
      return;
    }
    this.dispatch(setStrategyFallbackMode('http-polling'));
    this.pollTimer = timerHost.setInterval(() => {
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
      timerHost.clearInterval(this.pollTimer);
      this.pollTimer = null;
    }
  }

  private async pollOnce() {
    const token = this.tokenProvider();
    if (!token) {
      return;
    }
    try {
      const strategies = await this.dependencies.listStrategiesMapped(token);
      this.dispatch(setStrategies(strategies));
      const ids = strategies.map((strategy) => strategy.id);
      await Promise.all(
        ids.map(async (id) => {
          try {
            const metrics = await this.dependencies.getStrategyMetricsSnapshot(token, {
              strategyId: id,
              period: 'day'
            });
            if (metrics) {
              this.dispatch(setStrategyMetrics({ id, metrics }));
            }
          } catch (error) {
            console.warn('获取策略指标失败：', id, error);
          }
        })
      );
      const state = this.stateProvider();
      const selectedId = state.strategies.selectedId;
      if (selectedId) {
        try {
          const performanceEntry = state.strategies.performance[selectedId];
          const { period, snapshot: selectedPerformance } = pickPerformanceSnapshot(performanceEntry);
          const page = selectedPerformance?.page ?? 1;
          const pageSize = selectedPerformance?.pageSize ?? 10;
          const { performance, metrics } = await this.dependencies.getStrategyPerformanceSnapshot(
            token,
            {
              strategyId: selectedId,
              period,
              page,
              pageSize
            },
            selectedPerformance ?? null
          );
          this.dispatch(setStrategyPerformance({ id: selectedId, period, performance }));
          if (metrics) {
            this.dispatch(setStrategyMetrics({ id: selectedId, metrics }));
          }
        } catch (error) {
          console.warn('获取策略绩效失败：', selectedId, error);
        }
        const refreshedState = this.stateProvider();
        const candlesRequest = refreshedState.strategies.candlesRequest[selectedId];
        if (candlesRequest) {
          try {
            const candles = await this.dependencies.getStrategyCandlesSnapshot(token, {
              strategyId: selectedId,
              interval: candlesRequest.interval
            });
            this.dispatch(
              setStrategyCandles({
                id: selectedId,
                candles,
                request: {
                  interval: candlesRequest.interval,
                  intervalSeconds: candles.intervalSeconds ?? candlesRequest.intervalSeconds ?? null
                }
              })
            );
          } catch (error) {
            console.warn('获取策略蜡烛失败：', selectedId, error);
          }
        }
      }
    } catch (error) {
      console.warn('轮询策略列表失败：', error);
    }
  }

  private queueDetailRefresh(id: string) {
    if (!this.started) {
      return;
    }
    if (this.detailRefreshPromises.has(id)) {
      return;
    }
    const refreshPromise = this.refreshDetailStreams(id).finally(() => {
      this.detailRefreshPromises.delete(id);
    });
    this.detailRefreshPromises.set(id, refreshPromise);
  }

  private async refreshDetailStreams(id: string) {
    if (!this.started) {
      return;
    }
    const token = this.tokenProvider();
    if (!token) {
      return;
    }
    const state = this.stateProvider();
    const selectedId = state.strategies.selectedId;
    const hasPerformanceEntry = Object.prototype.hasOwnProperty.call(
      state.strategies.performance,
      id
    );
    const hasDetailEntry = Object.prototype.hasOwnProperty.call(state.strategies.details, id);
    if (selectedId !== id && !hasPerformanceEntry && !hasDetailEntry) {
      return;
    }
    const currentPerformanceEntry = state.strategies.performance[id];
    const { period, snapshot: currentPerformance } = pickPerformanceSnapshot(
      currentPerformanceEntry
    );
    const page = currentPerformance?.page ?? 1;
    const pageSize = currentPerformance?.pageSize ?? 10;
    try {
      const { performance, metrics } = await this.dependencies.getStrategyPerformanceSnapshot(
        token,
        {
          strategyId: id,
          period,
          page,
          pageSize
        },
        currentPerformance ?? null
      );
      this.dispatch(setStrategyPerformance({ id, period, performance }));
      if (metrics) {
        this.dispatch(setStrategyMetrics({ id, metrics }));
      }
    } catch (error) {
      console.warn('刷新策略绩效快照失败：', id, error);
    }

    const refreshedState = this.stateProvider();
    const candlesRequest = refreshedState.strategies.candlesRequest[id];
    if (!candlesRequest) {
      return;
    }
    try {
      const candles = await this.dependencies.getStrategyCandlesSnapshot(token, {
        strategyId: id,
        interval: candlesRequest.interval
      });
      this.dispatch(
        setStrategyCandles({
          id,
          candles,
          request: {
            interval: candlesRequest.interval,
            intervalSeconds: candles.intervalSeconds ?? candlesRequest.intervalSeconds ?? null
          }
        })
      );
    } catch (error) {
      console.warn('刷新策略蜡烛数据失败：', id, error);
    }
  }

  private send(message: Record<string, unknown>) {
    this.socketHandle?.send(message);
  }
}
