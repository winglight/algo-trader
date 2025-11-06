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
} from '../types';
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
  runsError: undefined,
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
};

const resetStreamSelection = (state: BacktestState): void => {
  state.stream.runId = null;
  state.stream.status = 'idle';
  state.stream.lastHeartbeatAt = null;
  state.stream.lastEventAt = null;
  state.stream.lastEvent = null;
  state.stream.error = undefined;
  state.stream.reconnectAttempts = 0;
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
        }
        return;
      }
      if (type === 'metric') {
        const point = payload as BacktestMetricPoint | undefined;
        if (point?.timestamp && typeof point.value === 'number') {
          appendMetric(state, runId, point);
        }
        return;
      }
      if (type === 'metrics') {
        const points = (payload as BacktestMetricPoint[] | undefined) ?? [];
        for (const point of points) {
          if (point?.timestamp && typeof point.value === 'number') {
            appendMetric(state, runId, point);
          }
        }
        return;
      }
      if (type === 'account') {
        const account = (payload as BacktestAccountSnapshot | undefined) ?? null;
        state.accountByRun[runId] = account;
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
      .addCase(fetchBacktestHistoryThunk.fulfilled, (state, action) => {
        const { run, logs, metrics, account, artifacts } = action.payload;
        ensureRun(state, run);
        state.logsByRun[run.id] = [...logs];
        state.metricsByRun[run.id] = [...metrics];
        state.accountByRun[run.id] = account ?? null;
        state.artifactsByRun[run.id] = [...artifacts];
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