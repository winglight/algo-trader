import { createAsyncThunk } from '@reduxjs/toolkit';
import type { OptimizerJobItem, OptimizerJobResultSnapshot } from '@features/optimizer/types';
import type { RootState } from '@store/index';
import {
  getOptimizerJobResult,
  getOptimizerJobSnapshot,
  listOptimizerJobs,
  submitOptimizerJobRequest,
  type OptimizerJobResultResponseData,
  type OptimizerJobSubmissionParams
} from '@services/optimizerApi';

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
