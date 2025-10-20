import { createAsyncThunk } from '@reduxjs/toolkit';
import type {
  OptimizerPlan,
  OptimizerPlanCombinationSummaryItem,
  OptimizerPlanReport,
  OptimizerPlanRunResult
} from '@features/optimizerPlans/types';
import type { RootState } from '@store/index';
import { addToast } from '@store/slices/toastSlice';
import {
  createOptimizerPlan,
  deleteOptimizerPlan,
  listOptimizerPlanReports,
  listOptimizerPlanCombinationSummary,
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
  listCombinationSummary: listOptimizerPlanCombinationSummary,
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

const ensureAuthToken = (thunkAPI: { getState: () => RootState }, message: string): string => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error(message);
  }
  return token;
};

const resolveErrorMessage = (error: unknown, fallback: string): string => {
  if (error instanceof Error && error.message) {
    return error.message;
  }
  if (typeof error === 'string') {
    return error;
  }
  return fallback;
};

export const deleteOptimizerPlanThunk = createAsyncThunk<
  string,
  { planId: string },
  { state: RootState }
>('optimizerPlans/delete', async ({ planId }, thunkAPI) => {
  try {
    const token = ensureAuthToken(thunkAPI, '缺少访问令牌，无法删除优化计划');
    const deleted = await optimizerPlanServiceAdapters.deletePlan(token, planId);
    if (!deleted) {
      throw new Error('优化计划删除失败或被拒绝');
    }
    thunkAPI.dispatch(
      addToast({ message: '优化计划已删除', variant: 'success', preventDuplicates: true })
    );
    return planId;
  } catch (error) {
    const message = resolveErrorMessage(error, '删除优化计划失败');
    thunkAPI.dispatch(
      addToast({
        message: `删除优化计划失败：${message}`,
        variant: 'error',
        preventDuplicates: true
      })
    );
    return thunkAPI.rejectWithValue(message);
  }
});

export const startOptimizerPlanThunk = createAsyncThunk<
  OptimizerPlan,
  { planId: string },
  { state: RootState }
>('optimizerPlans/start', async ({ planId }, thunkAPI) => {
  try {
    const token = ensureAuthToken(thunkAPI, '缺少访问令牌，无法启动优化计划');
    const result = await optimizerPlanServiceAdapters.startPlan(token, planId);
    thunkAPI.dispatch(
      addToast({ message: '优化计划已启动', variant: 'success', preventDuplicates: true })
    );
    return result;
  } catch (error) {
    const message = resolveErrorMessage(error, '启动优化计划失败');
    thunkAPI.dispatch(
      addToast({
        message: `启动优化计划失败：${message}`,
        variant: 'error',
        preventDuplicates: true
      })
    );
    return thunkAPI.rejectWithValue(message);
  }
});

export const stopOptimizerPlanThunk = createAsyncThunk<
  OptimizerPlan,
  { planId: string },
  { state: RootState }
>('optimizerPlans/stop', async ({ planId }, thunkAPI) => {
  try {
    const token = ensureAuthToken(thunkAPI, '缺少访问令牌，无法停止优化计划');
    const result = await optimizerPlanServiceAdapters.stopPlan(token, planId);
    thunkAPI.dispatch(
      addToast({ message: '优化计划已停止', variant: 'success', preventDuplicates: true })
    );
    return result;
  } catch (error) {
    const message = resolveErrorMessage(error, '停止优化计划失败');
    thunkAPI.dispatch(
      addToast({
        message: `停止优化计划失败：${message}`,
        variant: 'error',
        preventDuplicates: true
      })
    );
    return thunkAPI.rejectWithValue(message);
  }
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
  try {
    const token = ensureAuthToken(thunkAPI, '缺少访问令牌，无法执行优化计划');
    const result = await optimizerPlanServiceAdapters.runPlan(token, planId);
    thunkAPI.dispatch(
      addToast({ message: '优化计划执行已开始', variant: 'success', preventDuplicates: true })
    );
    return result;
  } catch (error) {
    const message = resolveErrorMessage(error, '执行优化计划失败');
    thunkAPI.dispatch(
      addToast({
        message: `执行优化计划失败：${message}`,
        variant: 'error',
        preventDuplicates: true
      })
    );
    return thunkAPI.rejectWithValue(message);
  }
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

export const loadOptimizerPlanCombinationSummary = createAsyncThunk<
  { planId: string; items: OptimizerPlanCombinationSummaryItem[] },
  { planId: string },
  { state: RootState }
>('optimizerPlans/loadCombinationSummary', async ({ planId }, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法加载组合汇总数据');
  }
  const items = await optimizerPlanServiceAdapters.listCombinationSummary(token, planId);
  return { planId, items };
});
