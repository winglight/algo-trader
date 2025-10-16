import { createAsyncThunk } from '@reduxjs/toolkit';
import type {
  OptimizerDomCoverageEntry,
  OptimizerJobItem,
  OptimizerJobResultSnapshot
} from '@features/optimizer/types';
import type { RootState } from '@store/index';
import {
  getOptimizerJobResult,
  getOptimizerJobSnapshot,
  listOptimizerJobs,
  submitOptimizerJobRequest,
  type OptimizerJobResultResponseData,
  type OptimizerJobSubmissionParams
} from '@services/optimizerApi';
import { fetchOptimizerDomCoverage } from '@services/optimizerApi';

export const optimizerServiceAdapters = {
  fetchDomCoverage: fetchOptimizerDomCoverage
};

export const loadOptimizerJobs = createAsyncThunk<OptimizerJobItem[], void, { state: RootState }>(
  'optimizer/loadJobs',
  async (_, thunkAPI) => {
    const token = thunkAPI.getState().auth.token;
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
    if (!token) {
      throw new Error('缺少访问令牌，无法刷新优化任务状态');
    }
    return getOptimizerJobSnapshot(token, params.jobId);
  }
);

export const submitOptimizerJob = createAsyncThunk<
  OptimizerJobItem,
  OptimizerJobSubmissionParams,
  { state: RootState }
>('optimizer/submitJob', async (params, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法提交优化任务');
  }
  return submitOptimizerJobRequest(token, params);
});

export const loadOptimizerJobResult = createAsyncThunk<
  OptimizerJobResultResponseData,
  { jobId: string },
  { state: RootState }
>('optimizer/loadJobResult', async (params, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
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
  const token = state.auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法查询 DOM 覆盖信息');
  }
  const job = state.optimizer.jobs.find((item) => item.id === jobId);
  if (!job) {
    throw new Error('未找到指定的优化任务，无法查询 DOM 覆盖信息');
  }
  const symbolCandidate = job.metadata?.symbol ?? job.metadata?.instrument ?? null;
  if (typeof symbolCandidate !== 'string' || symbolCandidate.trim() === '') {
    throw new Error('优化任务缺少 symbol 元数据，无法查询 DOM 覆盖信息');
  }
  const symbol = symbolCandidate.trim();
  const coverage = await optimizerServiceAdapters.fetchDomCoverage(token, symbol, limit);
  return { jobId, symbol, coverage };
});
