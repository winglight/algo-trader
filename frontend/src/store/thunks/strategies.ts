import { createAsyncThunk } from '@reduxjs/toolkit';
import type {
  StrategyFileItem,
  StrategyItem,
  StrategyMetricsSnapshot,
  StrategyPerformanceSnapshot,
  StrategyParameterConfig,
  StrategyScheduleWindow,
  StrategyTemplateItem,
  StrategyDetailSummary,
  StrategyRiskSettings,
  StrategyRuntimeDetail,
  StrategyCandlesSnapshot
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
  type StrategyMutationPayload,
  type StrategyMutationWarningPayload,
  getStrategyDetailSnapshot,
  getStrategyRuntimeSnapshot,
  updateStrategySummary,
  getStrategyRiskSettings,
  saveStrategyRiskSettingsRequest,
  type StrategyRuntimeParams,
  type StrategySummaryUpdateParams,
  type StrategyRiskSettingsMutation,
  getStrategyCandlesSnapshot,
  type StrategyCandlesParams,
  updateStrategyParametersRequest,
  type StrategyParameterUpdateParams,
  deleteStrategyRequest,
  type StrategyDeleteParams
} from '@services/strategyApi';
import { addToast } from '@store/slices/toastSlice';

const normalizeStrategyId = (value: string | number): string =>
  typeof value === 'string' ? value : String(value);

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
  {
    id: string;
    period: string;
    performance: StrategyPerformanceSnapshot;
    metrics: StrategyMetricsSnapshot | null;
  },
  StrategyPerformanceParams,
  { state: RootState }
>('strategies/loadPerformance', async (params, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法加载策略绩效');
  }
  const id = normalizeStrategyId(params.strategyId);
  const period = params.period ?? 'day';
  const existing = thunkAPI.getState().strategies.performance[id]?.[period] ?? null;
  const nextParams: StrategyPerformanceParams = {
    ...params,
    pageSize: params.pageSize ?? 10
  };
  const sections = nextParams.sections;
  const { performance, metrics } = await getStrategyPerformanceSnapshot(
    token,
    nextParams,
    existing,
    sections
  );
  return { id, period, performance, metrics };
});

export const loadStrategyDetail = createAsyncThunk<
  { id: string; detail: StrategyDetailSummary; runtime: StrategyRuntimeDetail; risk: StrategyRiskSettings },
  { strategyId: string },
  { state: RootState }
>('strategies/loadDetail', async ({ strategyId }, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法加载策略详情');
  }
  const snapshot = await getStrategyDetailSnapshot(token, strategyId);
  return { id: strategyId, detail: snapshot.detail, runtime: snapshot.runtime, risk: snapshot.risk };
});

export const loadStrategyRuntime = createAsyncThunk<
  { id: string; runtime: StrategyRuntimeDetail },
  StrategyRuntimeParams,
  { state: RootState }
>('strategies/loadRuntime', async (params, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法刷新运行时指标');
  }
  const runtime = await getStrategyRuntimeSnapshot(token, params);
  const id = normalizeStrategyId(params.strategyId);
  return { id, runtime };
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
  const id = normalizeStrategyId(params.strategyId);
  return { id, metrics };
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

export const updateStrategySummarySettings = createAsyncThunk<
  { id: string; detail: StrategyDetailSummary },
  StrategySummaryUpdateParams,
  { state: RootState }
>('strategies/updateSummary', async (params, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法更新策略摘要');
  }
  const detail = await updateStrategySummary(token, params);
  const id = normalizeStrategyId(params.strategyId);
  return { id, detail };
});

export const loadStrategyRiskSettings = createAsyncThunk<
  { id: string; risk: StrategyRiskSettings },
  { strategyId: string },
  { state: RootState }
>('strategies/loadRiskSettings', async ({ strategyId }, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法加载风险设置');
  }
  const risk = await getStrategyRiskSettings(token, strategyId);
  return { id: strategyId, risk };
});

export const saveStrategyRiskSettings = createAsyncThunk<
  { id: string; risk: StrategyRiskSettings },
  StrategyRiskSettingsMutation,
  { state: RootState }
>('strategies/saveRiskSettings', async (params, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法保存风险设置');
  }
  const risk = await saveStrategyRiskSettingsRequest(token, params);
  return { id: params.strategyId, risk };
});

export const loadStrategyCandles = createAsyncThunk<
  { id: string; candles: StrategyCandlesSnapshot },
  StrategyCandlesParams,
  { state: RootState }
>('strategies/loadCandles', async (params, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法获取策略蜡烛图数据');
  }
  const candles = await getStrategyCandlesSnapshot(token, params);
  const id = normalizeStrategyId(params.strategyId);
  return { id, candles };
});

export const updateStrategyParameters = createAsyncThunk<
  { id: string; parameters: Record<string, unknown> },
  StrategyParameterUpdateParams,
  { state: RootState }
>('strategies/updateParameters', async (params, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法更新策略参数');
  }
  const parameters = await updateStrategyParametersRequest(token, params);
  const id = normalizeStrategyId(params.strategyId);
  return { id, parameters };
});

const mapRecordToItem = (record: StrategyRecordPayload): StrategyItem => {
  return mapStrategyRecord(record);
};

const notifyStrategyWarnings = (
  dispatch: (action: unknown) => unknown,
  warnings?: StrategyMutationWarningPayload[] | null
): void => {
  if (!warnings?.length) {
    return;
  }
  warnings.forEach((warning) => {
    const code = warning.code?.trim() ?? 'auto_start_failed';
    let message = warning.message?.trim() || '策略已保存，但未能立即启动';
    if (code === 'auto_start_weekend_blocked') {
      message = '周末不能执行策略';
    }
    dispatch(
      addToast({
        message,
        variant: 'info',
        preventDuplicates: true
      })
    );
  });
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
  tags: payload.tags ?? null,
  filePath: payload.filePath ?? null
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

export const deleteStrategy = createAsyncThunk<
  string,
  StrategyDeleteParams,
  { state: RootState }
>('strategies/delete', async (params, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法删除策略');
  }
  await deleteStrategyRequest(token, params);
  return normalizeStrategyId(params.strategyId);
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
  const response = await createStrategyRequest(token, toMutationPayload(payload));
  notifyStrategyWarnings(thunkAPI.dispatch, response.warnings ?? null);
  return mapRecordToItem(response.strategy);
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
  const response = await updateStrategyRequest(token, {
    strategyId: payload.id,
    payload: toMutationPayload(payload)
  });
  notifyStrategyWarnings(thunkAPI.dispatch, response.warnings ?? null);
  return mapRecordToItem(response.strategy);
});
