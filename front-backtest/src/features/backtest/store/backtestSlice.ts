import { createSelector, createSlice, type PayloadAction } from '@reduxjs/toolkit';
import type {
  BacktestAccountSnapshot,
  BacktestArtifactDescriptor,
  BacktestEquityPoint,
  BacktestFormValues,
  BacktestHistoryPayload,
  BacktestMetricAggregate,
  BacktestMetricAggregationResult,
  BacktestMetricPoint,
  BacktestPerformanceStats,
  BacktestPlaybackMode,
  BacktestPlaybackState,
  BacktestPlaybackStatus,
  BacktestPriceBar,
  BacktestRunLogEntry,
  BacktestRunStatus,
  BacktestRunSummary,
  BacktestStreamEvent,
  BacktestStreamState,
  BacktestTimelineEvent
} from '../types';
import {
  cancelBacktestRunThunk,
  deleteBacktestRunThunk,
  downloadBacktestArtifactThunk,
  fetchBacktestHistoryThunk,
  loadBacktestRuns,
  pauseBacktestRunThunk,
  reloadBacktestRun,
  resumeBacktestRunThunk,
  startBacktestRun
} from '@store/thunks/backtest';

interface BacktestState {
  runs: BacktestRunSummary[];
  runsStatus: 'idle' | 'loading' | 'succeeded' | 'failed';
  runsError?: string;
  selectedRunId: string | null;
  logsByRun: Record<string, BacktestRunLogEntry[]>;
  metricsByRun: Record<string, BacktestMetricPoint[]>;
  accountByRun: Record<string, BacktestAccountSnapshot | null>;
  artifactsByRun: Record<string, BacktestArtifactDescriptor[]>;
  priceBarsByRun: Record<string, BacktestPriceBar[]>;
  equityByRun: Record<string, BacktestEquityPoint[]>;
  accountSnapshotsByRun: Record<string, BacktestAccountSnapshot[]>;
  formDefaults: Partial<BacktestFormValues> | null;
  stream: BacktestStreamState;
  playback: BacktestPlaybackState;
}

const sortRuns = (runs: BacktestRunSummary[]): void => {
  runs.sort((a, b) => new Date(b.updatedAt).getTime() - new Date(a.updatedAt).getTime());
};

const initialState: BacktestState = {
  runs: [],
  runsStatus: 'idle',
  runsError: undefined,
  selectedRunId: null,
  logsByRun: {},
  metricsByRun: {},
  accountByRun: {},
  artifactsByRun: {},
  priceBarsByRun: {},
  equityByRun: {},
  accountSnapshotsByRun: {},
  formDefaults: null,
  stream: {
    status: 'idle',
    runId: null,
    lastHeartbeatAt: null,
    lastEventAt: null,
    reconnectAttempts: 0,
    lastEvent: null
  },
  playback: {
    mode: 'realtime',
    status: 'idle',
    runId: null,
    cursorIndex: -1,
    cursorTimestamp: null,
    timeline: [],
    timelinesByRun: {},
    currentAccount: null,
    error: undefined
  }
};

const timestampToNumber = (value: string): number => {
  const parsed = Date.parse(value);
  return Number.isFinite(parsed) ? parsed : 0;
};

const sortByTimestampAscending = <T extends { timestamp: string }>(list: T[]): void => {
  list.sort((a, b) => timestampToNumber(a.timestamp) - timestampToNumber(b.timestamp));
};

const toTimestamp = (value: unknown): string | null => {
  if (typeof value === 'string' && value.trim()) {
    const parsed = Date.parse(value);
    return Number.isFinite(parsed) ? new Date(parsed).toISOString() : null;
  }
  if (typeof value === 'number' && Number.isFinite(value)) {
    return new Date(value).toISOString();
  }
  return null;
};

const toNumeric = (value: unknown): number | null => {
  if (typeof value === 'number' && Number.isFinite(value)) {
    return value;
  }
  if (typeof value === 'string' && value.trim()) {
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
};

const normalizePriceBar = (value: unknown): BacktestPriceBar | null => {
  if (!value || typeof value !== 'object') {
    return null;
  }
  const record = value as Record<string, unknown>;
  const timestamp =
    toTimestamp(record['timestamp']) ??
    toTimestamp(record['time']) ??
    toTimestamp(record['ts']);
  const open = toNumeric(record['open'] ?? record['o']);
  const high = toNumeric(record['high'] ?? record['h']);
  const low = toNumeric(record['low'] ?? record['l']);
  const close = toNumeric(record['close'] ?? record['c']);
  if (!timestamp || open == null || high == null || low == null || close == null) {
    return null;
  }
  const volume = toNumeric(record['volume'] ?? record['v']);
  return {
    timestamp,
    open,
    high,
    low,
    close,
    volume: volume ?? null
  };
};

const mergePriceBars = (
  current: BacktestPriceBar[] | undefined,
  next: BacktestPriceBar[]
): BacktestPriceBar[] => {
  if (!current?.length && !next.length) {
    return [];
  }
  const map = new Map<string, BacktestPriceBar>();
  for (const bar of current ?? []) {
    map.set(bar.timestamp, bar);
  }
  for (const bar of next) {
    map.set(bar.timestamp, bar);
  }
  const merged = Array.from(map.values());
  sortByTimestampAscending(merged);
  return merged;
};

const mergeEquityCurve = (
  current: BacktestEquityPoint[] | undefined,
  next: BacktestEquityPoint[]
): BacktestEquityPoint[] => {
  if (!current?.length && !next.length) {
    return [];
  }
  const map = new Map<string, BacktestEquityPoint>();
  for (const point of current ?? []) {
    map.set(point.timestamp, point);
  }
  for (const point of next) {
    map.set(point.timestamp, point);
  }
  const merged = Array.from(map.values());
  sortByTimestampAscending(merged);
  return merged;
};

const appendAccountSnapshot = (
  current: BacktestAccountSnapshot[] | undefined,
  snapshot: BacktestAccountSnapshot
): BacktestAccountSnapshot[] => {
  const list = [...(current ?? [])];
  const index = list.findIndex((item) => item.timestamp === snapshot.timestamp);
  if (index === -1) {
    list.push(snapshot);
  } else {
    list[index] = snapshot;
  }
  sortByTimestampAscending(list);
  return list;
};

const setPlaybackTimeline = (
  state: BacktestState,
  runId: string,
  events: BacktestTimelineEvent[],
  status?: BacktestPlaybackStatus
): void => {
  const sorted = [...events];
  sortByTimestampAscending(sorted);
  state.playback.timelinesByRun[runId] = sorted;
  if (state.playback.runId === runId) {
    state.playback.timeline = sorted;
    const lastIndex = sorted.length ? sorted.length - 1 : -1;
    if (state.playback.mode === 'realtime') {
      state.playback.cursorIndex = lastIndex;
      state.playback.cursorTimestamp = lastIndex >= 0 ? sorted[lastIndex].timestamp : null;
      state.playback.currentAccount = null;
    } else if (state.playback.cursorIndex > lastIndex) {
      state.playback.cursorIndex = lastIndex;
      state.playback.cursorTimestamp = lastIndex >= 0 ? sorted[lastIndex].timestamp : null;
      state.playback.currentAccount = null;
    }
    if (status) {
      state.playback.status = sorted.length ? status : 'idle';
    } else if (!sorted.length && state.playback.status !== 'loading') {
      state.playback.status = 'idle';
    }
  } else if (status && state.playback.runId === runId) {
    state.playback.status = sorted.length ? status : 'idle';
  }
};

const mergePlaybackEvents = (
  state: BacktestState,
  runId: string,
  events: BacktestTimelineEvent[]
): void => {
  if (!events.length) {
    return;
  }
  const existing = state.playback.timelinesByRun[runId] ?? [];
  const merged = [...existing];
  for (const event of events) {
    const index = merged.findIndex(
      (item) => item.type === event.type && item.timestamp === event.timestamp
    );
    if (index === -1) {
      merged.push(event);
    } else {
      merged[index] = event;
    }
  }
  setPlaybackTimeline(state, runId, merged);
};

const resolvePlaybackAccountAtIndex = (
  timeline: BacktestTimelineEvent[],
  index: number
): BacktestAccountSnapshot | null => {
  if (index < 0 || !timeline.length) {
    return null;
  }
  const clampedIndex = Math.min(index, timeline.length - 1);
  for (let cursor = clampedIndex; cursor >= 0; cursor -= 1) {
    const event = timeline[cursor];
    if (event.type === 'account') {
      return (event.payload as BacktestAccountSnapshot) ?? null;
    }
  }
  return null;
};

const findTimelineIndexByTimestamp = (
  timeline: BacktestTimelineEvent[],
  timestamp: string
): number => {
  if (!timeline.length) {
    return -1;
  }
  const target = timestampToNumber(timestamp);
  let index = -1;
  for (let i = 0; i < timeline.length; i += 1) {
    if (timestampToNumber(timeline[i].timestamp) <= target) {
      index = i;
    } else {
      break;
    }
  }
  return index;
};

const updatePlaybackCursor = (state: BacktestState, index: number): void => {
  const timeline = state.playback.timeline;
  const lastIndex = timeline.length ? timeline.length - 1 : -1;
  const clampedIndex = Math.max(Math.min(index, lastIndex), -1);
  state.playback.cursorIndex = clampedIndex;
  state.playback.cursorTimestamp =
    clampedIndex >= 0 && timeline[clampedIndex]
      ? timeline[clampedIndex].timestamp
      : null;
  if (state.playback.mode === 'playback') {
    state.playback.currentAccount = resolvePlaybackAccountAtIndex(timeline, clampedIndex);
  } else {
    state.playback.currentAccount = null;
  }
};

const convertHistoryToTimeline = (history: BacktestHistoryPayload): BacktestTimelineEvent[] => {
  const events: BacktestTimelineEvent[] = [];
  for (const entry of history.logs ?? []) {
    if (entry?.timestamp) {
      events.push({ timestamp: entry.timestamp, type: 'log', payload: entry });
    }
  }
  for (const metric of history.metrics ?? []) {
    if (metric?.timestamp) {
      events.push({ timestamp: metric.timestamp, type: 'metric', payload: metric });
    }
  }
  const account = history.account ?? null;
  if (account?.timestamp) {
    events.push({ timestamp: account.timestamp, type: 'account', payload: account });
    for (const point of account.equityCurve ?? []) {
      if (point?.timestamp) {
        events.push({ timestamp: point.timestamp, type: 'equity', payload: point });
      }
    }
  }
  sortByTimestampAscending(events);
  return events;
};

const ensureRun = (state: BacktestState, run: BacktestRunSummary): void => {
  const index = state.runs.findIndex((existing) => existing.id === run.id);
  if (index === -1) {
    state.runs.push(run);
  } else {
    state.runs[index] = { ...state.runs[index], ...run };
  }
  sortRuns(state.runs);
};

const resetStreamSelection = (state: BacktestState): void => {
  state.stream.runId = null;
  state.stream.status = 'idle';
  state.stream.lastHeartbeatAt = null;
  state.stream.lastEventAt = null;
  state.stream.lastEvent = null;
  state.stream.error = undefined;
  state.stream.reconnectAttempts = 0;
  state.playback.runId = null;
  state.playback.timeline = [];
  state.playback.cursorIndex = -1;
  state.playback.cursorTimestamp = null;
  state.playback.mode = 'realtime';
  if (state.playback.status !== 'loading') {
    state.playback.status = 'idle';
  }
  state.playback.currentAccount = null;
  state.playback.error = undefined;
};

const ensureSelectedRunExists = (state: BacktestState): void => {
  if (!state.selectedRunId) {
    resetStreamSelection(state);
    return;
  }
  const exists = state.runs.some((run) => run.id === state.selectedRunId);
  if (!exists) {
    state.selectedRunId = null;
    resetStreamSelection(state);
  }
};

const appendLog = (state: BacktestState, runId: string, entry: BacktestRunLogEntry): void => {
  const entries = state.logsByRun[runId] ?? [];
  if (!entries.some((item) => item.id === entry.id)) {
    entries.push(entry);
    entries.sort((a, b) => new Date(a.timestamp).getTime() - new Date(b.timestamp).getTime());
  }
  state.logsByRun[runId] = entries;
};

const appendMetric = (state: BacktestState, runId: string, point: BacktestMetricPoint): void => {
  const list = state.metricsByRun[runId] ?? [];
  list.push(point);
  list.sort((a, b) => new Date(a.timestamp).getTime() - new Date(b.timestamp).getTime());
  state.metricsByRun[runId] = list;
};

const upsertArtifact = (
  state: BacktestState,
  runId: string,
  artifact: BacktestArtifactDescriptor
): void => {
  const list = state.artifactsByRun[runId] ?? [];
  const index = list.findIndex((item) => item.id === artifact.id);
  if (index === -1) {
    list.push(artifact);
  } else {
    list[index] = { ...list[index], ...artifact };
  }
  list.sort((a, b) => new Date(b.createdAt).getTime() - new Date(a.createdAt).getTime());
  state.artifactsByRun[runId] = list;
};

const normalizeMetricKey = (value: string): string =>
  value
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/gi, '_')
    .replace(/^_+|_+$/g, '');

const computeMetricAggregation = (
  metrics: BacktestMetricPoint[]
): BacktestMetricAggregationResult => {
  if (!metrics.length) {
    return { latest: [], aggregates: [] };
  }
  const map = new Map<
    string,
    {
      metric: string;
      latest: BacktestMetricPoint | null;
      first: BacktestMetricPoint | null;
      min: number | null;
      max: number | null;
      sum: number;
      count: number;
    }
  >();
  for (const point of metrics) {
    const key = normalizeMetricKey(point.metric || 'metric');
    const entry = map.get(key) ?? {
      metric: point.metric,
      latest: null,
      first: null,
      min: null,
      max: null,
      sum: 0,
      count: 0
    };
    if (!entry.first) {
      entry.first = point;
    }
    entry.latest = point;
    entry.count += 1;
    entry.sum += point.value;
    entry.min = entry.min == null ? point.value : Math.min(entry.min, point.value);
    entry.max = entry.max == null ? point.value : Math.max(entry.max, point.value);
    entry.metric = entry.metric ?? point.metric;
    map.set(key, entry);
  }
  const latest: BacktestMetricPoint[] = [];
  const aggregates: BacktestMetricAggregate[] = [];
  for (const entry of map.values()) {
    if (entry.latest) {
      latest.push(entry.latest);
    }
    aggregates.push({
      metric: entry.metric ?? 'metric',
      latest: entry.latest,
      first: entry.first,
      min: entry.min,
      max: entry.max,
      average: entry.count ? entry.sum / entry.count : null,
      count: entry.count
    });
  }
  latest.sort((a, b) => a.metric.localeCompare(b.metric));
  aggregates.sort((a, b) => a.metric.localeCompare(b.metric));
  return { latest, aggregates };
};

const getLatestMetricValue = (
  metrics: BacktestMetricPoint[],
  candidateKeys: string[]
): BacktestMetricPoint | null => {
  if (!metrics.length) {
    return null;
  }
  const normalizedKeys = candidateKeys.map((key) => normalizeMetricKey(key));
  let latest: BacktestMetricPoint | null = null;
  for (const point of metrics) {
    const key = normalizeMetricKey(point.metric);
    if (normalizedKeys.some((candidate) => key === candidate || key.endsWith(`_${candidate}`))) {
      latest = point;
    }
  }
  return latest;
};

const computeMaxDrawdown = (values: number[]): number | null => {
  if (!values.length) {
    return null;
  }
  let peak = values[0];
  let maxDrawdown = 0;
  for (const value of values) {
    if (value > peak) {
      peak = value;
    }
    if (peak > 0) {
      const drawdown = (peak - value) / peak;
      if (drawdown > maxDrawdown) {
        maxDrawdown = drawdown;
      }
    }
  }
  return maxDrawdown;
};

const computePerformanceStats = (
  metrics: BacktestMetricPoint[],
  equity: BacktestEquityPoint[],
  snapshots: BacktestAccountSnapshot[],
  account: BacktestAccountSnapshot | null
): BacktestPerformanceStats | null => {
  if (!metrics.length && !equity.length && !snapshots.length && !account) {
    return null;
  }

  const equityValues = equity
    .map((point) => (Number.isFinite(point.value) ? point.value : null))
    .filter((value): value is number => value != null);

  const sortedSnapshots = [...snapshots].sort(
    (a, b) => timestampToNumber(a.timestamp) - timestampToNumber(b.timestamp)
  );

  const resolveBalance = (snapshot: BacktestAccountSnapshot | null | undefined): number | null => {
    if (!snapshot) {
      return null;
    }
    if (Number.isFinite(snapshot.balance)) {
      return snapshot.balance;
    }
    const equityPoint = snapshot.equityCurve?.[snapshot.equityCurve.length - 1];
    return equityPoint && Number.isFinite(equityPoint.value) ? equityPoint.value : null;
  };

  let initialEquity: number | null = equityValues.length ? equityValues[0] : null;
  let finalEquity: number | null = equityValues.length ? equityValues[equityValues.length - 1] : null;

  if (initialEquity == null) {
    initialEquity = resolveBalance(sortedSnapshots[0]) ?? resolveBalance(account);
  }
  if (finalEquity == null) {
    finalEquity = resolveBalance(sortedSnapshots[sortedSnapshots.length - 1]) ?? resolveBalance(account);
  }

  const netProfit =
    initialEquity != null && finalEquity != null ? finalEquity - initialEquity : null;
  const totalReturn =
    initialEquity != null && initialEquity !== 0 && finalEquity != null
      ? netProfit! / initialEquity
      : null;

  let maxDrawdown = computeMaxDrawdown(equityValues);
  if (maxDrawdown == null) {
    const drawdownMetric = getLatestMetricValue(metrics, [
      'max_drawdown',
      '最大回撤',
      'maxDrawdown'
    ]);
    if (drawdownMetric && Number.isFinite(drawdownMetric.value)) {
      const drawdownValue = Math.abs(drawdownMetric.value);
      maxDrawdown = drawdownValue > 1 ? drawdownValue / 100 : drawdownValue;
    }
  }

  const winRateMetric = getLatestMetricValue(metrics, [
    'win_rate',
    'winRate',
    '胜率'
  ]);
  const tradeCountMetric = getLatestMetricValue(metrics, [
    'trade_count',
    'trades',
    '交易次数'
  ]);
  const winsMetric = getLatestMetricValue(metrics, ['wins', 'win_trades', '盈利次数']);

  let winRate: number | null = null;
  if (winRateMetric && Number.isFinite(winRateMetric.value)) {
    winRate = winRateMetric.value > 1 ? winRateMetric.value / 100 : winRateMetric.value;
  } else if (winsMetric?.value != null && tradeCountMetric?.value) {
    winRate = tradeCountMetric.value ? winsMetric.value / tradeCountMetric.value : null;
  }

  const sharpeMetric = getLatestMetricValue(metrics, ['sharpe_ratio', 'sharpe']);
  const profitFactorMetric = getLatestMetricValue(metrics, ['profit_factor']);

  const timestamps: string[] = [];
  if (equity.length) {
    timestamps.push(equity[equity.length - 1].timestamp);
  }
  if (metrics.length) {
    timestamps.push(metrics[metrics.length - 1].timestamp);
  }
  if (sortedSnapshots.length) {
    timestamps.push(sortedSnapshots[sortedSnapshots.length - 1].timestamp);
  }

  const lastUpdatedAt = timestamps.length
    ? new Date(
        Math.max(
          ...timestamps
            .map((value) => timestampToNumber(value))
            .filter((value) => Number.isFinite(value))
        )
      ).toISOString()
    : null;

  return {
    initialEquity,
    finalEquity,
    netProfit,
    totalReturn,
    maxDrawdown,
    winRate,
    tradeCount: tradeCountMetric?.value ?? null,
    sharpeRatio: sharpeMetric?.value ?? null,
    profitFactor: profitFactorMetric?.value ?? null,
    lastUpdatedAt
  };
};

const toRunStatus = (value: unknown): BacktestRunStatus | undefined => {
  const normalized = typeof value === 'string' ? value.toLowerCase() : '';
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
      return undefined;
  }
};

const createSliceStateUpdate = (state: BacktestState, run: BacktestRunSummary): void => {
  ensureRun(state, run);
  if (state.selectedRunId === run.id) {
    state.stream.runId = run.id;
  }
};

const backtestSlice = createSlice({
  name: 'backtest',
  initialState,
  reducers: {
    setBacktestRuns(state, action: PayloadAction<BacktestRunSummary[]>) {
      state.runs = [...action.payload];
      sortRuns(state.runs);
      ensureSelectedRunExists(state);
      state.runsStatus = 'succeeded';
      state.runsError = undefined;
    },
    setBacktestRunsStatus(state, action: PayloadAction<BacktestState['runsStatus']>) {
      state.runsStatus = action.payload;
    },
    setBacktestRunsError(state, action: PayloadAction<string | undefined>) {
      state.runsError = action.payload;
    },
    refreshBacktestRuns(state) {
      state.runsStatus = 'loading';
      state.runsError = undefined;
    },
    upsertBacktestRun(state, action: PayloadAction<BacktestRunSummary>) {
      ensureRun(state, action.payload);
    },
    setBacktestFormDefaults(state, action: PayloadAction<Partial<BacktestFormValues> | null>) {
      state.formDefaults = action.payload;
    },
    selectBacktestRun(state, action: PayloadAction<string | null>) {
      const runId = action.payload;
      state.selectedRunId = runId;
      if (runId) {
        state.stream.runId = runId;
        state.playback.runId = runId;
        const timeline = state.playback.timelinesByRun[runId] ?? [];
        state.playback.timeline = timeline;
        const lastIndex = timeline.length ? timeline.length - 1 : -1;
        state.playback.cursorIndex = lastIndex;
        state.playback.cursorTimestamp = lastIndex >= 0 ? timeline[lastIndex].timestamp : null;
        state.playback.mode = 'realtime';
        state.playback.currentAccount = null;
        if (state.playback.status !== 'loading') {
          state.playback.status = timeline.length ? 'ready' : 'idle';
        }
      } else {
        resetStreamSelection(state);
      }
    },
    replaceRunLogs(
      state,
      action: PayloadAction<{ runId: string; entries: BacktestRunLogEntry[] }>
    ) {
      const { runId, entries } = action.payload;
      state.logsByRun[runId] = [...entries].sort(
        (a, b) => new Date(a.timestamp).getTime() - new Date(b.timestamp).getTime()
      );
    },
    appendRunLog(state, action: PayloadAction<{ runId: string; entry: BacktestRunLogEntry }>) {
      appendLog(state, action.payload.runId, action.payload.entry);
    },
    setRunMetrics(state, action: PayloadAction<{ runId: string; points: BacktestMetricPoint[] }>) {
      const { runId, points } = action.payload;
      state.metricsByRun[runId] = [...points].sort(
        (a, b) => new Date(a.timestamp).getTime() - new Date(b.timestamp).getTime()
      );
    },
    appendRunMetric(state, action: PayloadAction<{ runId: string; point: BacktestMetricPoint }>) {
      appendMetric(state, action.payload.runId, action.payload.point);
    },
    setRunAccountSnapshot(
      state,
      action: PayloadAction<{ runId: string; snapshot: BacktestAccountSnapshot | null }>
    ) {
      state.accountByRun[action.payload.runId] = action.payload.snapshot;
    },
    setRunArtifacts(
      state,
      action: PayloadAction<{ runId: string; artifacts: BacktestArtifactDescriptor[] }>
    ) {
      const { runId, artifacts } = action.payload;
      state.artifactsByRun[runId] = [...artifacts].sort(
        (a, b) => new Date(b.createdAt).getTime() - new Date(a.createdAt).getTime()
      );
    },
    upsertRunArtifact(
      state,
      action: PayloadAction<{ runId: string; artifact: BacktestArtifactDescriptor }>
    ) {
      upsertArtifact(state, action.payload.runId, action.payload.artifact);
    },
    setStreamState(state, action: PayloadAction<Partial<BacktestStreamState>>) {
      state.stream = {
        ...state.stream,
        ...action.payload
      };
    },
    incrementReconnectAttempt(state) {
      state.stream.reconnectAttempts += 1;
    },
    setPlaybackMode(state, action: PayloadAction<BacktestPlaybackMode>) {
      const mode = action.payload;
      if (state.playback.mode === mode) {
        return;
      }
      state.playback.mode = mode;
      if (mode === 'realtime') {
        const timeline = state.playback.timeline;
        const lastIndex = timeline.length ? timeline.length - 1 : -1;
        state.playback.cursorIndex = lastIndex;
        state.playback.cursorTimestamp = lastIndex >= 0 ? timeline[lastIndex].timestamp : null;
        if (state.playback.status !== 'loading') {
          state.playback.status = timeline.length ? 'ready' : 'idle';
        }
        state.playback.currentAccount = null;
      } else {
        const hasTimeline = state.playback.timeline.length > 0;
        if (hasTimeline && state.playback.cursorIndex < 0) {
          updatePlaybackCursor(state, 0);
        } else {
          updatePlaybackCursor(state, state.playback.cursorIndex);
        }
        if (state.playback.status === 'idle') {
          state.playback.status = hasTimeline ? 'ready' : 'idle';
        }
      }
    },
    setPlaybackStatus(state, action: PayloadAction<BacktestPlaybackStatus>) {
      const status = action.payload;
      const timeline = state.playback.timeline;
      if (status === 'playing' && !timeline.length) {
        state.playback.status = 'idle';
        state.playback.mode = 'realtime';
        return;
      }
      state.playback.status = status;
      if (status === 'playing' || status === 'paused' || status === 'ready' || status === 'ended') {
        state.playback.mode = 'playback';
        if (timeline.length && state.playback.cursorIndex < 0) {
          updatePlaybackCursor(state, 0);
        } else {
          updatePlaybackCursor(state, state.playback.cursorIndex);
        }
        if (status === 'ended') {
          updatePlaybackCursor(state, timeline.length ? timeline.length - 1 : -1);
        }
      } else if (status === 'idle') {
        state.playback.mode = 'realtime';
        state.playback.currentAccount = null;
        const lastIndex = timeline.length ? timeline.length - 1 : -1;
        state.playback.cursorIndex = lastIndex;
        state.playback.cursorTimestamp = lastIndex >= 0 ? timeline[lastIndex].timestamp : null;
      }
    },
    seekPlayback(
      state,
      action: PayloadAction<{ index?: number | null; timestamp?: string | null }>
    ) {
      const { index, timestamp } = action.payload;
      let targetIndex = typeof index === 'number' ? index : state.playback.cursorIndex;
      if (timestamp) {
        const resolved = findTimelineIndexByTimestamp(state.playback.timeline, timestamp);
        if (resolved !== -1) {
          targetIndex = resolved;
        }
      }
      updatePlaybackCursor(state, targetIndex);
      if (
        state.playback.mode === 'playback' &&
        state.playback.timeline.length &&
        state.playback.cursorIndex >= state.playback.timeline.length - 1
      ) {
        state.playback.status = 'ended';
      }
    },
    stepPlayback(state, action: PayloadAction<number>) {
      const step = action.payload;
      const length = state.playback.timeline.length;
      if (!length) {
        return;
      }
      const current = state.playback.cursorIndex;
      let nextIndex = current;
      if (current < 0) {
        nextIndex = step > 0 ? 0 : -1;
      } else {
        nextIndex = current + step;
      }
      if (nextIndex >= length) {
        nextIndex = length - 1;
      }
      if (nextIndex < -1) {
        nextIndex = -1;
      }
      updatePlaybackCursor(state, nextIndex);
      if (state.playback.mode === 'playback') {
        if (nextIndex >= length - 1) {
          state.playback.status = 'ended';
        } else if (state.playback.status === 'ended') {
          state.playback.status = 'paused';
        }
      }
    },
    setPlaybackError(state, action: PayloadAction<string | undefined>) {
      state.playback.error = action.payload;
    },
    handleStreamEvent(state, action: PayloadAction<BacktestStreamEvent>) {
      const { runId, type, payload, receivedAt } = action.payload;
      state.stream.lastEventAt = receivedAt;
      state.stream.lastEvent = action.payload;
      if (!runId) {
        return;
      }
      if (type === 'heartbeat') {
        state.stream.lastHeartbeatAt = receivedAt;
        return;
      }
      if (type === 'history') {
        const history = payload as BacktestHistoryPayload | undefined;
        if (!history) {
          return;
        }
        createSliceStateUpdate(state, history.run);
        state.logsByRun[runId] = [...history.logs].sort((a, b) =>
          timestampToNumber(a.timestamp) - timestampToNumber(b.timestamp)
        );
        state.metricsByRun[runId] = [...history.metrics].sort((a, b) =>
          timestampToNumber(a.timestamp) - timestampToNumber(b.timestamp)
        );
        state.accountByRun[runId] = history.account ?? null;
        state.accountSnapshotsByRun[runId] = history.account?.timestamp
          ? appendAccountSnapshot([], history.account)
          : [];
        state.equityByRun[runId] = history.account?.equityCurve
          ? mergeEquityCurve([], history.account.equityCurve)
          : [];
        state.priceBarsByRun[runId] = state.priceBarsByRun[runId] ?? [];
        state.artifactsByRun[runId] = [...history.artifacts];
        const timeline = convertHistoryToTimeline(history);
        setPlaybackTimeline(state, runId, timeline, 'ready');
        state.playback.error = undefined;
        return;
      }
      if (type === 'status') {
        if (payload && typeof payload === 'object') {
          const record = payload as Record<string, unknown>;
          const status = toRunStatus(record['status']);
          const summary: BacktestRunSummary = {
            id: runId,
            name: typeof record['name'] === 'string' ? record['name'] : runId,
            strategyId:
              typeof record['strategyId'] === 'string'
                ? record['strategyId']
                : typeof record['strategy_id'] === 'string'
                ? (record['strategy_id'] as string)
                : 'unknown-strategy',
            symbol: typeof record['symbol'] === 'string' ? (record['symbol'] as string) : 'UNKNOWN',
            timeframe:
              typeof record['timeframe'] === 'string'
                ? (record['timeframe'] as string)
                : typeof record['bar_size'] === 'string'
                ? (record['bar_size'] as string)
                : typeof record['barSize'] === 'string'
                ? (record['barSize'] as string)
                : '1h',
            status: status ?? 'pending',
            createdAt:
              typeof record['createdAt'] === 'string'
                ? (record['createdAt'] as string)
                : typeof record['created_at'] === 'string'
                ? (record['created_at'] as string)
                : new Date().toISOString(),
            updatedAt:
              typeof record['updatedAt'] === 'string'
                ? (record['updatedAt'] as string)
                : typeof record['updated_at'] === 'string'
                ? (record['updated_at'] as string)
                : new Date().toISOString(),
            startedAt:
              typeof record['startedAt'] === 'string'
                ? (record['startedAt'] as string)
                : (record['started_at'] as string | undefined),
            completedAt:
              typeof record['completedAt'] === 'string'
                ? (record['completedAt'] as string)
                : (record['completed_at'] as string | undefined),
            durationSeconds:
              typeof record['duration_seconds'] === 'number'
                ? (record['duration_seconds'] as number)
                : (record['durationSeconds'] as number | undefined),
            metadata: (record['metadata'] as Record<string, unknown> | undefined) ?? undefined
          };
          createSliceStateUpdate(state, summary);
        }
        return;
      }
      if (type === 'log') {
        const entry = payload as BacktestRunLogEntry | undefined;
        if (entry?.id) {
          appendLog(state, runId, entry);
          if (entry.timestamp) {
            mergePlaybackEvents(state, runId, [
              { timestamp: entry.timestamp, type: 'log', payload: entry }
            ]);
          }
        }
        return;
      }
      if (type === 'metric') {
        const point = payload as BacktestMetricPoint | undefined;
        if (point?.timestamp && typeof point.value === 'number') {
          appendMetric(state, runId, point);
          mergePlaybackEvents(state, runId, [
            { timestamp: point.timestamp, type: 'metric', payload: point }
          ]);
        }
        return;
      }
      if (type === 'metrics') {
        const points = (payload as BacktestMetricPoint[] | undefined) ?? [];
        for (const point of points) {
          if (point?.timestamp && typeof point.value === 'number') {
            appendMetric(state, runId, point);
            mergePlaybackEvents(state, runId, [
              { timestamp: point.timestamp, type: 'metric', payload: point }
            ]);
          }
        }
        return;
      }
      if (type === 'account') {
        const account = (payload as BacktestAccountSnapshot | undefined) ?? null;
        state.accountByRun[runId] = account;
        if (account) {
          state.accountSnapshotsByRun[runId] = appendAccountSnapshot(
            state.accountSnapshotsByRun[runId],
            account
          );
          if (account.equityCurve?.length) {
            state.equityByRun[runId] = mergeEquityCurve(
              state.equityByRun[runId],
              account.equityCurve
            );
            const lastPoint = account.equityCurve[account.equityCurve.length - 1];
            if (lastPoint?.timestamp) {
              mergePlaybackEvents(state, runId, [
                { timestamp: lastPoint.timestamp, type: 'equity', payload: lastPoint }
              ]);
            }
          }
          if (account.timestamp) {
            mergePlaybackEvents(state, runId, [
              { timestamp: account.timestamp, type: 'account', payload: account }
            ]);
          }
        }
        return;
      }
      if (type === 'bar' || type === 'bars') {
        const entries = Array.isArray(payload) ? payload : [payload];
        const bars = entries
          .map((value) => normalizePriceBar(value))
          .filter((value): value is BacktestPriceBar => Boolean(value));
        if (bars.length) {
          state.priceBarsByRun[runId] = mergePriceBars(state.priceBarsByRun[runId], bars);
          mergePlaybackEvents(
            state,
            runId,
            bars.map((bar) => ({ timestamp: bar.timestamp, type: 'bar', payload: bar }))
          );
        }
        return;
      }
      if (type === 'artifact') {
        const artifact = payload as BacktestArtifactDescriptor | undefined;
        if (artifact?.id) {
          upsertArtifact(state, runId, artifact);
        }
        return;
      }
      if (type === 'artifacts') {
        const artifacts = (payload as BacktestArtifactDescriptor[] | undefined) ?? [];
        for (const artifact of artifacts) {
          if (artifact?.id) {
            upsertArtifact(state, runId, artifact);
          }
        }
      }
    }
  },
  extraReducers: (builder) => {
    builder
      .addCase(loadBacktestRuns.pending, (state) => {
        state.runsStatus = 'loading';
        state.runsError = undefined;
      })
      .addCase(loadBacktestRuns.fulfilled, (state, action) => {
        state.runs = [...action.payload];
        sortRuns(state.runs);
        ensureSelectedRunExists(state);
        state.runsStatus = 'succeeded';
        state.runsError = undefined;
      })
      .addCase(loadBacktestRuns.rejected, (state, action) => {
        state.runsStatus = 'failed';
        state.runsError = action.error.message;
      })
      .addCase(startBacktestRun.fulfilled, (state, action) => {
        ensureRun(state, action.payload);
        state.selectedRunId = action.payload.id;
        state.stream.runId = action.payload.id;
      })
      .addCase(reloadBacktestRun.fulfilled, (state, action) => {
        ensureRun(state, action.payload);
      })
      .addCase(fetchBacktestHistoryThunk.pending, (state, action) => {
        const runId = action.meta.arg;
        state.playback.status = 'loading';
        state.playback.error = undefined;
        if (runId) {
          state.playback.runId = runId;
        }
      })
      .addCase(fetchBacktestHistoryThunk.fulfilled, (state, action) => {
        const { run, logs, metrics, account, artifacts } = action.payload;
        ensureRun(state, run);
        state.logsByRun[run.id] = [...logs].sort((a, b) =>
          timestampToNumber(a.timestamp) - timestampToNumber(b.timestamp)
        );
        state.metricsByRun[run.id] = [...metrics].sort((a, b) =>
          timestampToNumber(a.timestamp) - timestampToNumber(b.timestamp)
        );
        state.accountByRun[run.id] = account ?? null;
        state.accountSnapshotsByRun[run.id] = account?.timestamp
          ? appendAccountSnapshot([], account)
          : [];
        state.equityByRun[run.id] = account?.equityCurve
          ? mergeEquityCurve([], account.equityCurve)
          : [];
        state.priceBarsByRun[run.id] = state.priceBarsByRun[run.id] ?? [];
        state.artifactsByRun[run.id] = [...artifacts];
        const timeline = convertHistoryToTimeline({
          run,
          logs,
          metrics,
          account,
          artifacts
        });
        setPlaybackTimeline(state, run.id, timeline, 'ready');
        if (state.playback.status === 'loading') {
          state.playback.status = timeline.length ? 'ready' : 'idle';
        }
        if (state.playback.runId === run.id && state.playback.mode !== 'playback') {
          const lastIndex = timeline.length ? timeline.length - 1 : -1;
          state.playback.cursorIndex = lastIndex;
          state.playback.cursorTimestamp =
            lastIndex >= 0 ? timeline[lastIndex].timestamp : null;
        }
        state.playback.error = undefined;
      })
      .addCase(fetchBacktestHistoryThunk.rejected, (state, action) => {
        state.playback.status = 'idle';
        state.playback.error = action.error.message;
      })
      .addCase(pauseBacktestRunThunk.fulfilled, (state, action) => {
        ensureRun(state, action.payload);
      })
      .addCase(resumeBacktestRunThunk.fulfilled, (state, action) => {
        ensureRun(state, action.payload);
      })
      .addCase(cancelBacktestRunThunk.fulfilled, (state, action) => {
        ensureRun(state, action.payload);
      })
      .addCase(deleteBacktestRunThunk.fulfilled, (state, action) => {
        const runId = action.payload;
        state.runs = state.runs.filter((run) => run.id !== runId);
        if (state.selectedRunId === runId) {
          state.selectedRunId = null;
          resetStreamSelection(state);
        }
      })
      .addCase(downloadBacktestArtifactThunk.fulfilled, (state, action) => {
        const artifact = action.payload;
        const runId = state.selectedRunId;
        if (runId && artifact?.id) {
          upsertArtifact(state, runId, artifact);
        }
      });
  }
});

export const {
  setBacktestRuns,
  setBacktestRunsStatus,
  setBacktestRunsError,
  refreshBacktestRuns,
  upsertBacktestRun,
  setBacktestFormDefaults,
  selectBacktestRun,
  replaceRunLogs,
  appendRunLog,
  setRunMetrics,
  appendRunMetric,
  setRunAccountSnapshot,
  setRunArtifacts,
  upsertRunArtifact,
  setStreamState,
  incrementReconnectAttempt,
  setPlaybackMode,
  setPlaybackStatus,
  seekPlayback,
  stepPlayback,
  setPlaybackError,
  handleStreamEvent
} = backtestSlice.actions;

export default backtestSlice.reducer;

export const selectBacktestRuns = (state: { backtest: BacktestState }) => state.backtest.runs;
export const selectBacktestSelectedRunId = (state: { backtest: BacktestState }) =>
  state.backtest.selectedRunId;
export const selectBacktestRunsStatus = (state: { backtest: BacktestState }) =>
  state.backtest.runsStatus;
export const selectBacktestRunsError = (state: { backtest: BacktestState }) =>
  state.backtest.runsError;
export const selectBacktestStream = (state: { backtest: BacktestState }) => state.backtest.stream;
export const selectBacktestRunById = (state: { backtest: BacktestState }, runId: string) =>
  state.backtest.runs.find((run) => run.id === runId) ?? null;
export const selectBacktestLogs = (state: { backtest: BacktestState }, runId: string) =>
  state.backtest.logsByRun[runId] ?? [];
export const selectBacktestMetrics = (state: { backtest: BacktestState }, runId: string) =>
  state.backtest.metricsByRun[runId] ?? [];
export const selectBacktestAccount = (state: { backtest: BacktestState }, runId: string) =>
  state.backtest.accountByRun[runId] ?? null;
export const selectBacktestArtifacts = (state: { backtest: BacktestState }, runId: string) =>
  state.backtest.artifactsByRun[runId] ?? [];
export const selectBacktestPriceBars = (state: { backtest: BacktestState }, runId: string) =>
  state.backtest.priceBarsByRun[runId] ?? [];
export const selectBacktestEquityCurve = (state: { backtest: BacktestState }, runId: string) =>
  state.backtest.equityByRun[runId] ?? [];
export const selectBacktestAccountSnapshots = (
  state: { backtest: BacktestState },
  runId: string
) => state.backtest.accountSnapshotsByRun[runId] ?? [];
export const selectBacktestPlayback = (state: { backtest: BacktestState }) => state.backtest.playback;

const selectMetricsInternal = (state: { backtest: BacktestState }, runId: string) =>
  state.backtest.metricsByRun[runId] ?? [];
const selectEquityInternal = (state: { backtest: BacktestState }, runId: string) =>
  state.backtest.equityByRun[runId] ?? [];
const selectSnapshotsInternal = (state: { backtest: BacktestState }, runId: string) =>
  state.backtest.accountSnapshotsByRun[runId] ?? [];
const selectAccountInternal = (state: { backtest: BacktestState }, runId: string) =>
  state.backtest.accountByRun[runId] ?? null;

export const selectBacktestMetricAggregates = createSelector(
  [selectMetricsInternal],
  (metrics): BacktestMetricAggregationResult => computeMetricAggregation(metrics)
);

export const selectBacktestPerformanceStats = createSelector(
  [selectMetricsInternal, selectEquityInternal, selectSnapshotsInternal, selectAccountInternal],
  (
    metrics,
    equity,
    snapshots,
    account
  ): BacktestPerformanceStats | null => computePerformanceStats(metrics, equity, snapshots, account)
);
