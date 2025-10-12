import { createAsyncThunk } from '@reduxjs/toolkit';
import type {
  StrategyFileItem,
  StrategyItem,
  StrategyMetricsSnapshot,
  StrategyPerformanceSnapshot,
  StrategyParameterConfig,
  StrategyScheduleWindow,
  StrategyTemplateItem
} from '@features/dashboard/types';
import type { RootState } from '@store/index';
import {
  getStrategyMetricsSnapshot,
  getStrategyPerformanceSnapshot,
  listStrategiesMapped,
  listStrategyTemplatesMapped,
  listStrategyFilesMapped,
  mapStrategyRecord,
  startStrategyRequest,
  stopStrategyRequest,
  createStrategyRequest,
  updateStrategyRequest,
  type StrategyMetricsParams,
  type StrategyPerformanceParams,
  type StrategyStartParams,
  type StrategyStopParams,
  type StrategyRecordPayload,
  type StrategyMutationPayload
} from '@services/strategyApi';

export const loadStrategies = createAsyncThunk<StrategyItem[], void, { state: RootState }>(
  'strategies/loadList',
  async (_, thunkAPI) => {
    const token = thunkAPI.getState().auth.token;
    if (!token) {
      throw new Error('缺少访问令牌，无法加载策略列表');
    }
    return listStrategiesMapped(token);
  }
);

export const loadStrategyPerformance = createAsyncThunk<
  { id: string; performance: StrategyPerformanceSnapshot; metrics: StrategyMetricsSnapshot | null },
  StrategyPerformanceParams,
  { state: RootState }
>('strategies/loadPerformance', async (params, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法加载策略绩效');
  }
  const { performance, metrics } = await getStrategyPerformanceSnapshot(token, params);
  return { id: params.strategyId, performance, metrics };
});

export const loadStrategyMetrics = createAsyncThunk<
  { id: string; metrics: StrategyMetricsSnapshot | null },
  StrategyMetricsParams,
  { state: RootState }
>('strategies/loadMetrics', async (params, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法加载策略指标');
  }
  const metrics = await getStrategyMetricsSnapshot(token, params);
  return { id: params.strategyId, metrics };
});

export const loadStrategyTemplates = createAsyncThunk<
  StrategyTemplateItem[],
  void,
  { state: RootState }
>('strategies/loadTemplates', async (_, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法获取策略模板');
  }
  return listStrategyTemplatesMapped(token);
});

export const loadStrategyFiles = createAsyncThunk<
  StrategyFileItem[],
  void,
  { state: RootState }
>('strategies/loadFiles', async (_, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法获取策略文件列表');
  }
  return listStrategyFilesMapped(token);
});

const mapRecordToItem = (record: StrategyRecordPayload): StrategyItem => {
  return mapStrategyRecord(record);
};

export interface SaveStrategyArgs {
  id?: string;
  name: string;
  symbol: string;
  mode: StrategyItem['mode'];
  templateId?: string | null;
  description?: string | null;
  skipWeekends?: boolean;
  windows: StrategyScheduleWindow[];
  parameters: StrategyParameterConfig[];
  enabled?: boolean;
  active?: boolean;
  tags?: string[];
  filePath?: string | null;
}

const toMutationPayload = (payload: SaveStrategyArgs): StrategyMutationPayload => ({
  name: payload.name,
  symbol: payload.symbol,
  mode: payload.mode,
  templateId: payload.templateId ?? null,
  description: payload.description ?? null,
  skipWeekends: payload.skipWeekends ?? true,
  windows: payload.windows,
  parameters: payload.parameters,
  enabled: payload.enabled,
  active: payload.active,
  tags: payload.tags ?? null
});

export const startStrategy = createAsyncThunk<
  StrategyItem,
  StrategyStartParams,
  { state: RootState }
>('strategies/start', async (params, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法启动策略');
  }
  const record = await startStrategyRequest(token, params);
  return mapRecordToItem(record);
});

export const stopStrategy = createAsyncThunk<
  StrategyItem,
  StrategyStopParams,
  { state: RootState }
>('strategies/stop', async (params, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法停止策略');
  }
  const record = await stopStrategyRequest(token, params);
  return mapRecordToItem(record);
});

export const createStrategy = createAsyncThunk<
  StrategyItem,
  SaveStrategyArgs,
  { state: RootState }
>('strategies/create', async (payload, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法创建策略');
  }
  const record = await createStrategyRequest(token, toMutationPayload(payload));
  return mapRecordToItem(record);
});

export const updateStrategy = createAsyncThunk<
  StrategyItem,
  SaveStrategyArgs,
  { state: RootState }
>('strategies/update', async (payload, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法更新策略');
  }
  if (!payload.id) {
    throw new Error('缺少策略 ID，无法更新策略');
  }
  const record = await updateStrategyRequest(token, {
    strategyId: payload.id,
    payload: toMutationPayload(payload)
  });
  return mapRecordToItem(record);
});
