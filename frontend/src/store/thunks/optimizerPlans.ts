import { createAsyncThunk } from '@reduxjs/toolkit';
import type { OptimizerPlan, OptimizerPlanReport, OptimizerPlanRunResult } from '@features/optimizerPlans/types';
import type { RootState } from '@store/index';
import {
  createOptimizerPlan,
  deleteOptimizerPlan,
  listOptimizerPlanReports,
  listOptimizerPlans,
  runOptimizerPlan,
  startOptimizerPlan,
  stopOptimizerPlan,
  stopOptimizerTask,
  updateOptimizerPlan,
  type OptimizerPlanMutationParams
} from '@services/optimizerApi';

export const optimizerPlanServiceAdapters = {
  listPlans: listOptimizerPlans,
  createPlan: createOptimizerPlan,
  updatePlan: updateOptimizerPlan,
  deletePlan: deleteOptimizerPlan,
  startPlan: startOptimizerPlan,
  stopPlan: stopOptimizerPlan,
  runPlan: runOptimizerPlan,
  listReports: listOptimizerPlanReports,
  stopTask: stopOptimizerTask
};

export const loadOptimizerPlans = createAsyncThunk<OptimizerPlan[], void, { state: RootState }>(
  'optimizerPlans/loadAll',
  async (_, thunkAPI) => {
    const token = thunkAPI.getState().auth.token;
    if (!token) {
      throw new Error('缺少访问令牌，无法加载优化计划列表');
    }
    return optimizerPlanServiceAdapters.listPlans(token);
  }
);

export const createOptimizerPlanThunk = createAsyncThunk<
  OptimizerPlan,
  OptimizerPlanMutationParams,
  { state: RootState }
>('optimizerPlans/create', async (params, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法创建优化计划');
  }
  return optimizerPlanServiceAdapters.createPlan(token, params);
});

export interface UpdateOptimizerPlanParams {
  planId: string;
  changes: OptimizerPlanMutationParams;
}

export const updateOptimizerPlanThunk = createAsyncThunk<
  OptimizerPlan,
  UpdateOptimizerPlanParams,
  { state: RootState }
>('optimizerPlans/update', async ({ planId, changes }, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法更新优化计划');
  }
  return optimizerPlanServiceAdapters.updatePlan(token, planId, changes);
});

export const deleteOptimizerPlanThunk = createAsyncThunk<
  string,
  { planId: string },
  { state: RootState }
>('optimizerPlans/delete', async ({ planId }, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法删除优化计划');
  }
  const deleted = await optimizerPlanServiceAdapters.deletePlan(token, planId);
  if (!deleted) {
    throw new Error('优化计划删除失败或被拒绝');
  }
  return planId;
});

export const startOptimizerPlanThunk = createAsyncThunk<
  OptimizerPlan,
  { planId: string },
  { state: RootState }
>('optimizerPlans/start', async ({ planId }, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法启动优化计划');
  }
  return optimizerPlanServiceAdapters.startPlan(token, planId);
});

export const stopOptimizerPlanThunk = createAsyncThunk<
  OptimizerPlan,
  { planId: string },
  { state: RootState }
>('optimizerPlans/stop', async ({ planId }, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法停止优化计划');
  }
  return optimizerPlanServiceAdapters.stopPlan(token, planId);
});

export const stopOptimizerTaskThunk = createAsyncThunk<
  { planId: string; taskId: string },
  { planId: string; taskId: string },
  { state: RootState }
>('optimizerPlans/stopTask', async ({ planId, taskId }, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法停止优化任务');
  }
  const accepted = await optimizerPlanServiceAdapters.stopTask(token, taskId);
  if (!accepted) {
    throw new Error('优化任务停止请求被拒绝');
  }
  return { planId, taskId };
});

export const runOptimizerPlanThunk = createAsyncThunk<
  OptimizerPlanRunResult,
  { planId: string },
  { state: RootState }
>('optimizerPlans/run', async ({ planId }, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法执行优化计划');
  }
  return optimizerPlanServiceAdapters.runPlan(token, planId);
});

export const loadOptimizerPlanReports = createAsyncThunk<
  { planId: string; reports: OptimizerPlanReport[] },
  { planId: string },
  { state: RootState }
>('optimizerPlans/loadReports', async ({ planId }, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法加载计划历史记录');
  }
  const reports = await optimizerPlanServiceAdapters.listReports(token, planId);
  return { planId, reports };
});
