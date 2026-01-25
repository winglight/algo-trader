import { createAsyncThunk } from '@reduxjs/toolkit';
import type { RootState } from '@store/index';
import type { BacktestFormValues, BacktestHistoryPayload, BacktestRunSummary } from '@features/backtest/types';
import {
  cancelBacktestRun,
  createBacktestRun,
  deleteBacktestRun,
  downloadBacktestArtifact,
  fetchBacktestHistory,
  fetchBacktestRun,
  listBacktestRuns,
  pauseBacktestRun,
  resumeBacktestRun
} from '@services/backtestApi';
import type { BacktestArtifactDescriptor } from '@features/backtest/types';
import { resolveAuthToken } from '@store/utils';

export const loadBacktestRuns = createAsyncThunk<BacktestRunSummary[], void, { state: RootState }>(
  'backtest/loadRuns',
  async (_, { getState }) => {
    const token = resolveAuthToken(getState());
    return listBacktestRuns(token);
  }
);

export const startBacktestRun = createAsyncThunk<BacktestRunSummary, BacktestFormValues, { state: RootState }>(
  'backtest/startRun',
  async (payload, { getState }) => {
    const token = resolveAuthToken(getState());
    return createBacktestRun(token, payload);
  }
);

export const reloadBacktestRun = createAsyncThunk<BacktestRunSummary, string, { state: RootState }>(
  'backtest/reloadRun',
  async (runId, { getState }) => {
    const token = resolveAuthToken(getState());
    return fetchBacktestRun(token, runId);
  }
);

export const fetchBacktestHistoryThunk = createAsyncThunk<BacktestHistoryPayload, string, { state: RootState }>(
  'backtest/fetchHistory',
  async (runId, { getState }) => {
    const token = resolveAuthToken(getState());
    return fetchBacktestHistory(token, runId);
  }
);

export const pauseBacktestRunThunk = createAsyncThunk<BacktestRunSummary, string, { state: RootState }>(
  'backtest/pauseRun',
  async (runId, { getState }) => {
    const token = resolveAuthToken(getState());
    return pauseBacktestRun(token, runId);
  }
);

export const resumeBacktestRunThunk = createAsyncThunk<BacktestRunSummary, string, { state: RootState }>(
  'backtest/resumeRun',
  async (runId, { getState }) => {
    const token = resolveAuthToken(getState());
    return resumeBacktestRun(token, runId);
  }
);

export const cancelBacktestRunThunk = createAsyncThunk<BacktestRunSummary, string, { state: RootState }>(
  'backtest/cancelRun',
  async (runId, { getState }) => {
    const token = resolveAuthToken(getState());
    return cancelBacktestRun(token, runId);
  }
);

export const deleteBacktestRunThunk = createAsyncThunk<string, string, { state: RootState }>(
  'backtest/deleteRun',
  async (runId, { getState }) => {
    const token = resolveAuthToken(getState());
    await deleteBacktestRun(token, runId);
    return runId;
  }
);

export const downloadBacktestArtifactThunk = createAsyncThunk<
  BacktestArtifactDescriptor,
  { runId: string; artifactId: string },
  { state: RootState }
>('backtest/downloadArtifact', async ({ runId, artifactId }, { getState }) => {
  const token = resolveAuthToken(getState());
  return downloadBacktestArtifact(token, runId, artifactId);
});
