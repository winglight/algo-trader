import { createAsyncThunk } from '@reduxjs/toolkit';
import type {
  OptimizerDomCoverageEntry,
  OptimizerJobItem,
  OptimizerJobResultSnapshot
} from '@features/optimizer/types';
import type { RootState } from '@store/index';
import {
  deleteOptimizerTask,
  fetchOptimizerDomCoverage,
  getOptimizerJobResult,
  getOptimizerJobSnapshot,
  listOptimizerJobs,
  type OptimizerJobResultResponseData
} from '@services/optimizerApi';
import {
  getDemoOptimizerDomCoverage,
  getDemoOptimizerJob,
  getDemoOptimizerJobResult,
  getDemoOptimizerJobs
} from '@demo/optimizerData';
import isDemoModeEnabled from '@utils/demoMode';
import { isPublicSessionToken } from '@store/publicSession';

const isPublicMode = (token: string | null | undefined): boolean =>
  isDemoModeEnabled() || isPublicSessionToken(token);

export const optimizerServiceAdapters = {
  fetchDomCoverage: fetchOptimizerDomCoverage
};

export const loadOptimizerJobs = createAsyncThunk<OptimizerJobItem[], void, { state: RootState }>(
  'optimizer/loadJobs',
  async (_, thunkAPI) => {
    const token = thunkAPI.getState().auth.token;
    if (isPublicMode(token)) {
      return getDemoOptimizerJobs();
    }
    if (!token) {
      throw new Error('缺少访问令牌，无法加载优化任务列表');
    }
    return listOptimizerJobs(token);
  }
);

export const refreshOptimizerJob = createAsyncThunk<OptimizerJobItem, { jobId: string }, { state: RootState }>(
  'optimizer/refreshJob',
  async (params, thunkAPI) => {
    const token = thunkAPI.getState().auth.token;
    if (isPublicMode(token)) {
      const job = getDemoOptimizerJob(params.jobId);
      if (!job) {
        throw new Error('演示数据中未找到指定的优化任务');
      }
      return job;
    }
    if (!token) {
      throw new Error('缺少访问令牌，无法刷新优化任务状态');
    }
    return getOptimizerJobSnapshot(token, params.jobId);
  }
);

export const loadOptimizerJobResult = createAsyncThunk<
  OptimizerJobResultResponseData,
  { jobId: string },
  { state: RootState }
>('optimizer/loadJobResult', async (params, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (isPublicMode(token)) {
    const result = getDemoOptimizerJobResult(params.jobId);
    if (!result) {
      throw new Error('演示数据中未找到该任务结果');
    }
    return result;
  }
  if (!token) {
    throw new Error('缺少访问令牌，无法查询优化任务结果');
  }
  return getOptimizerJobResult(token, params.jobId);
});

export type OptimizerJobResultUpdate = {
  jobId: string;
  status: OptimizerJobItem['status'];
  result: OptimizerJobResultSnapshot | null;
  error?: string | null;
};

export interface OptimizerDomCoverageResult {
  jobId: string;
  symbol: string;
  coverage: OptimizerDomCoverageEntry[];
}

export const loadOptimizerDomCoverage = createAsyncThunk<
  OptimizerDomCoverageResult,
  { jobId: string; limit?: number },
  { state: RootState }
>('optimizer/loadDomCoverage', async ({ jobId, limit }, thunkAPI) => {
  const state = thunkAPI.getState();
  const job = state.optimizer.jobs.find((item) => item.id === jobId);
  if (!job) {
    throw new Error('未找到指定的优化任务，无法查询 DOM 覆盖信息');
  }
  const symbolCandidate = job.metadata?.symbol ?? job.metadata?.instrument ?? null;
  if (typeof symbolCandidate !== 'string' || symbolCandidate.trim() === '') {
    throw new Error('优化任务缺少 symbol 元数据，无法查询 DOM 覆盖信息');
  }
  const symbol = symbolCandidate.trim();
  const token = state.auth.token;
  if (isPublicMode(token)) {
    const coverage = getDemoOptimizerDomCoverage(symbol);
    return { jobId, symbol, coverage };
  }
  if (!token) {
    throw new Error('缺少访问令牌，无法查询 DOM 覆盖信息');
  }
  const coverage = await optimizerServiceAdapters.fetchDomCoverage(token, symbol, limit);
  return { jobId, symbol, coverage };
});

export const deleteOptimizerJobThunk = createAsyncThunk<
  { jobId: string },
  { jobId: string },
  { state: RootState }
>('optimizer/deleteJob', async ({ jobId }, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (isPublicMode(token)) {
    throw new Error('演示模式下不支持删除优化任务');
  }
  if (!token) {
    throw new Error('缺少访问令牌，无法删除优化任务');
  }
  const deleted = await deleteOptimizerTask(token, jobId);
  if (!deleted) {
    throw new Error('优化器服务拒绝删除该任务');
  }
  return { jobId };
});
