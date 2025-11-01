import { createSlice, type PayloadAction } from '@reduxjs/toolkit';
import type {
  BacktestAccountSnapshot,
  BacktestArtifactDescriptor,
  BacktestFormValues,
  BacktestHistoryPayload,
  BacktestMetricPoint,
  BacktestRunLogEntry,
  BacktestRunStatus,
  BacktestRunSummary,
  BacktestStreamEvent,
  BacktestStreamState
} from '@features/backtest/types';
import {
  cancelBacktestRunThunk,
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
  formDefaults: Partial<BacktestFormValues> | null;
  stream: BacktestStreamState;
}

const sortRuns = (runs: BacktestRunSummary[]): void => {
  runs.sort((a, b) => new Date(b.updatedAt).getTime() - new Date(a.updatedAt).getTime());
};

const initialState: BacktestState = {
  runs: [],
  runsStatus: 'idle',
  selectedRunId: null,
  logsByRun: {},
  metricsByRun: {},
  accountByRun: {},
  artifactsByRun: {},
  formDefaults: null,
  stream: {
    status: 'idle',
    runId: null,
    lastHeartbeatAt: null,
    lastEventAt: null,
    reconnectAttempts: 0,
    lastEvent: null
  }
};

const ensureRun = (state: BacktestState, run: BacktestRunSummary): void => {
  const index = state.runs.findIndex((existing) => existing.id === run.id);
  if (index === -1) {
    state.runs.push(run);
  } else {
    state.runs[index] = { ...state.runs[index], ...run };
  }
  sortRuns(state.runs);
  if (!state.selectedRunId) {
    state.selectedRunId = state.runs[0]?.id ?? null;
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
      if (!state.selectedRunId || !state.runs.some((run) => run.id === state.selectedRunId)) {
        state.selectedRunId = state.runs[0]?.id ?? null;
      }
      state.runsStatus = 'succeeded';
    },
    setBacktestRunsStatus(state, action: PayloadAction<BacktestState['runsStatus']>) {
      state.runsStatus = action.payload;
    },
    setBacktestRunsError(state, action: PayloadAction<string | undefined>) {
      state.runsError = action.payload;
    },
    upsertBacktestRun(state, action: PayloadAction<BacktestRunSummary>) {
      ensureRun(state, action.payload);
    },
    setBacktestFormDefaults(state, action: PayloadAction<Partial<BacktestFormValues> | null>) {
      state.formDefaults = action.payload;
    },
    selectBacktestRun(state, action: PayloadAction<string | null>) {
      state.selectedRunId = action.payload;
      state.stream.runId = action.payload;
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
        state.logsByRun[runId] = [...history.logs];
        state.metricsByRun[runId] = [...history.metrics];
        state.accountByRun[runId] = history.account ?? null;
        state.artifactsByRun[runId] = [...history.artifacts];
        return;
      }
      if (type === 'status') {
        if (payload && typeof payload === 'object') {
          const record = payload as Record<string, unknown>;
          const status = toRunStatus(record['status']);
          const summary: BacktestRunSummary = {
            id: runId,
            name: typeof record['name'] === 'string' ? record['name'] : runId,
            strategyId: typeof record['strategyId'] === 'string'
              ? record['strategyId']
              : typeof record['strategy_id'] === 'string'
              ? (record['strategy_id'] as string)
              : 'unknown-strategy',
            symbol: typeof record['symbol'] === 'string' ? (record['symbol'] as string) : 'UNKNOWN',
            timeframe:
              typeof record['timeframe'] === 'string'
                ? (record['timeframe'] as string)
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
                : typeof record['started_at'] === 'string'
                ? (record['started_at'] as string)
                : undefined,
            completedAt:
              typeof record['completedAt'] === 'string'
                ? (record['completedAt'] as string)
                : typeof record['completed_at'] === 'string'
                ? (record['completed_at'] as string)
                : undefined,
            durationSeconds:
              typeof record['durationSeconds'] === 'number'
                ? (record['durationSeconds'] as number)
                : typeof record['duration_seconds'] === 'number'
                ? (record['duration_seconds'] as number)
                : undefined,
            metadata: (record['metadata'] as Record<string, unknown> | null) ?? undefined
          };
          ensureRun(state, summary);
        }
        return;
      }
      if (type === 'log') {
        if (payload && typeof payload === 'object') {
          const record = payload as Record<string, unknown>;
          const entry: BacktestRunLogEntry = {
            id: typeof record['id'] === 'string' ? (record['id'] as string) : `${runId}-${receivedAt}`,
            timestamp:
              typeof record['timestamp'] === 'string'
                ? (record['timestamp'] as string)
                : new Date().toISOString(),
            level:
              (typeof record['level'] === 'string'
                ? (record['level'] as string)
                : 'info') as BacktestRunLogEntry['level'],
            message: typeof record['message'] === 'string' ? (record['message'] as string) : '未知日志',
            context: (record['context'] as Record<string, unknown> | null) ?? null
          };
          appendLog(state, runId, entry);
        }
        return;
      }
      if (type === 'metric' || type === 'metrics') {
        const payloadArray = Array.isArray(payload) ? payload : [payload];
        for (const item of payloadArray) {
          if (!item || typeof item !== 'object') {
            continue;
          }
          const record = item as Record<string, unknown>;
          const metric = typeof record['metric'] === 'string' ? (record['metric'] as string) : 'equity';
          const value = Number(record['value']);
          if (!Number.isFinite(value)) {
            continue;
          }
          const point: BacktestMetricPoint = {
            metric,
            value,
            timestamp:
              typeof record['timestamp'] === 'string'
                ? (record['timestamp'] as string)
                : new Date().toISOString()
          };
          appendMetric(state, runId, point);
        }
        return;
      }
      if (type === 'account') {
        if (!payload || typeof payload !== 'object') {
          return;
        }
        const record = payload as Record<string, unknown>;
        const snapshot: BacktestAccountSnapshot = {
          timestamp:
            typeof record['timestamp'] === 'string'
              ? (record['timestamp'] as string)
              : new Date().toISOString(),
          balance: Number(record['balance']) || 0,
          equityCurve: Array.isArray(record['equityCurve'])
            ? (record['equityCurve'] as BacktestMetricPoint[]).map((point) => ({
                timestamp: (point as BacktestMetricPoint).timestamp,
                value: (point as BacktestMetricPoint).value
              }))
            : [],
          cash: typeof record['cash'] === 'number' ? (record['cash'] as number) : null,
          unrealizedPnl:
            typeof record['unrealizedPnl'] === 'number'
              ? (record['unrealizedPnl'] as number)
              : typeof record['unrealized_pnl'] === 'number'
              ? (record['unrealized_pnl'] as number)
              : null,
          realizedPnl:
            typeof record['realizedPnl'] === 'number'
              ? (record['realizedPnl'] as number)
              : typeof record['realized_pnl'] === 'number'
              ? (record['realized_pnl'] as number)
              : null,
          positions: Array.isArray(record['positions'])
            ? (record['positions'] as Array<Record<string, unknown>>).map((position) => ({
                symbol: typeof position['symbol'] === 'string' ? (position['symbol'] as string) : 'UNKNOWN',
                quantity: Number(position['quantity']) || 0,
                avgPrice:
                  typeof position['avgPrice'] === 'number'
                    ? (position['avgPrice'] as number)
                    : typeof position['avg_price'] === 'number'
                    ? (position['avg_price'] as number)
                    : null,
                marketPrice:
                  typeof position['marketPrice'] === 'number'
                    ? (position['marketPrice'] as number)
                    : typeof position['market_price'] === 'number'
                    ? (position['market_price'] as number)
                    : null,
                pnl:
                  typeof position['pnl'] === 'number'
                    ? (position['pnl'] as number)
                    : typeof position['p_n_l'] === 'number'
                    ? (position['p_n_l'] as number)
                    : null
              }))
            : []
        };
        state.accountByRun[runId] = snapshot;
        return;
      }
      if (type === 'artifact' || type === 'artifacts') {
        const payloadArray = Array.isArray(payload) ? payload : [payload];
        for (const item of payloadArray) {
          if (!item || typeof item !== 'object') {
            continue;
          }
          const record = item as Record<string, unknown>;
          const artifact: BacktestArtifactDescriptor = {
            id: typeof record['id'] === 'string' ? (record['id'] as string) : `${runId}-${Date.now()}`,
            name: typeof record['name'] === 'string' ? (record['name'] as string) : '回测导出',
            type: typeof record['type'] === 'string' ? (record['type'] as string) : 'application/octet-stream',
            size:
              typeof record['size'] === 'number'
                ? (record['size'] as number)
                : typeof record['bytes'] === 'number'
                ? (record['bytes'] as number)
                : undefined,
            createdAt:
              typeof record['createdAt'] === 'string'
                ? (record['createdAt'] as string)
                : typeof record['created_at'] === 'string'
                ? (record['created_at'] as string)
                : new Date().toISOString(),
            downloadUrl: typeof record['downloadUrl'] === 'string' ? (record['downloadUrl'] as string) : undefined
          };
          upsertArtifact(state, runId, artifact);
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
        state.runsStatus = 'succeeded';
        if (!state.selectedRunId || !state.runs.some((run) => run.id === state.selectedRunId)) {
          state.selectedRunId = state.runs[0]?.id ?? null;
        }
      })
      .addCase(loadBacktestRuns.rejected, (state, action) => {
        state.runsStatus = 'failed';
        state.runsError = action.error.message;
      })
      .addCase(startBacktestRun.fulfilled, (state, action) => {
        ensureRun(state, action.payload);
      })
      .addCase(reloadBacktestRun.fulfilled, (state, action) => {
        ensureRun(state, action.payload);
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
      .addCase(fetchBacktestHistoryThunk.fulfilled, (state, action) => {
        const { run, logs, metrics, account, artifacts } = action.payload;
        createSliceStateUpdate(state, run);
        state.logsByRun[run.id] = [...logs];
        state.metricsByRun[run.id] = [...metrics];
        state.accountByRun[run.id] = account ?? null;
        state.artifactsByRun[run.id] = [...artifacts];
      })
      .addCase(downloadBacktestArtifactThunk.fulfilled, (state, action) => {
        const artifact = action.payload;
        const runId = action.meta.arg.runId;
        if (runId) {
          upsertArtifact(state, runId, artifact);
        }
      });
  }
});

export const {
  setBacktestRuns,
  setBacktestRunsStatus,
  setBacktestRunsError,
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
  handleStreamEvent
} = backtestSlice.actions;

export default backtestSlice.reducer;

export const selectBacktestRuns = (state: { backtest: BacktestState }) => state.backtest.runs;
export const selectBacktestSelectedRunId = (state: { backtest: BacktestState }) =>
  state.backtest.selectedRunId;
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
