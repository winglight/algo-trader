import { createAsyncThunk } from '@reduxjs/toolkit';
import type {
  StrategyFileItem,
  StrategyItem,
  StrategyMetricsSnapshot,
  StrategyPerformanceSnapshot,
  StrategyOrderItem,
  StrategyParameterConfig,
  StrategyScheduleWindow,
  StrategyTemplateItem,
  StrategyDetailSummary,
  StrategyRiskSettings,
  StrategyRuntimeDetail,
  StrategyCandlesSnapshot,
  ScannerChildRuntime,
  ScannerRuntimeState,
  ScannerSelectionLite,
  StrategyRiskLogEntry,
  StrategySubscriptionStatusEntry,
  StrategySignalTimelineItem,
  StrategyProcessingLogEntry
} from '@features/dashboard/types';
import type { RootState } from '@store/index';
import {
  fetchStrategies,
  fetchStrategyPerformanceSummary,
  fetchStrategyPerformanceOrders,
  fetchStrategyPerformanceCharts,
  fetchStrategyPerformanceCalendar,
  fetchStrategyDetail,
  fetchStrategyRuntimeDetail,
  fetchStrategyRiskLogs,
  fetchScannerMetadata,
  getStrategyDetailSnapshot,
  getStrategyRuntimeSnapshot,
  getStrategyMetricsSnapshot,
  listStrategiesMapped,
  listStrategyTemplatesMapped,
  listStrategyFilesMapped,
  mapStrategyRecord,
  startStrategyRequest,
  stopStrategyRequest,
  resyncStrategySubscriptionRequest,
  createStrategyRequest,
  updateStrategyRequest,
  type StrategyMetricsParams,
  type StrategyPerformanceParams,
  type StrategyStartParams,
  type StrategyStopParams,
  type StrategyRecordPayload,
  type StrategyMutationPayload,
  type StrategyMutationWarningPayload,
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
  type StrategyDeleteParams,
  getScannerChildrenSnapshot,
  getScannerSummarySnapshot,
  syncScannerChildrenRequest,
  type StrategyRiskLogsParams,
  updateScannerSchedule,
  updateScannerProfile,
  updateScannerChildConfig,
  type ScannerScheduleUpdateParams,
  type ScannerProfileUpdateParams,
  type ScannerChildConfigUpdateParams,
  type ScannerMetadataPayload,
  StrategyApiError,
  runScannerChildStrategiesRequest,
  getStrategyTelemetrySlices
} from '@services/strategyApi';
import { addToast } from '@store/slices/toastSlice';

const normalizeStrategyId = (value: string | number): string =>
  typeof value === 'string' ? value : String(value);

const ensureAuthToken = (thunkAPI: { getState: () => RootState }, message: string): string => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error(message);
  }
  return token;
};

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

// 已废弃：使用独立的标签页加载函数替代
// export const loadStrategyPerformance = createAsyncThunk<...>

export const loadStrategyPerformanceSummary = createAsyncThunk<
  {
    id: string;
    period: string;
    summary: StrategyPerformanceSnapshot['summary'];
  },
  {
    strategyId: string | number;
    period?: string;
    page?: number;
    pageSize?: number;
  },
  { state: RootState, condition: (params: { strategyId: string | number; period?: string }, api: { getState: () => RootState }) => boolean }
>('strategies/loadPerformanceSummary', async (params, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法加载策略绩效摘要');
  }
  const { fetchStrategyPerformanceSummary } = await import('@services/strategyApi');
  const response = await fetchStrategyPerformanceSummary(token, params);
  // Ensure strategy_id/id is properly typed as string | number
  const strategyId = (response.strategy_id ?? response.id) as string | number;
  const id = normalizeStrategyId(strategyId);
  // Ensure period is a string, not an empty object
  const responsePeriod = typeof response.period === 'string' ? response.period : undefined;
  const paramsPeriod = typeof params.period === 'string' ? params.period : undefined;
  const period = responsePeriod ?? paramsPeriod ?? 'day';
  // Cast summary to the correct type
  const summary = response.summary as StrategyPerformanceSnapshot['summary'];
  return { id, period, summary };
}, {
  condition: (params, { getState }) => {
    const state = getState();
    const id = normalizeStrategyId(params.strategyId);
    const status = state.strategies.summaryStatus[id];
    if (status === 'loading') {
      return false;
    }
    return true;
  }
});

export const loadStrategyPerformanceOrders = createAsyncThunk<
  {
    id: string;
    period: string;
    orders: StrategyPerformanceSnapshot['orders'];
    page: number;
    pageSize: number;
    totalOrders: number;
    hasNext: boolean;
    marketTimezone?: string | null;
  },
  {
    strategyId: string | number;
    period?: string;
    page?: number;
    pageSize?: number;
    startDate?: string; // ISO date string
    endDate?: string; // ISO date string
  },
  { state: RootState }
>('strategies/loadPerformanceOrders', async (params, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法加载策略订单');
  }
  const { fetchStrategyPerformanceOrders, mapStrategyPerformance } = await import('@services/strategyApi');
  const response = await fetchStrategyPerformanceOrders(token, params);
  // Ensure strategy_id/id is properly typed as string | number
  const strategyId = (response.strategy_id ?? response.id) as string | number;
  const id = normalizeStrategyId(strategyId);
  // Ensure period is a string, not an empty object
  const responsePeriod = typeof response.period === 'string' ? response.period : undefined;
  const paramsPeriod = typeof params.period === 'string' ? params.period : undefined;
  const period = responsePeriod ?? paramsPeriod ?? 'day';
  // Use shared mapper to ensure correct order item shape and pagination fields
  const mapped = mapStrategyPerformance(id, response, period, undefined, ['orders']);
  const orders = (mapped.orders ?? []) as StrategyOrderItem[];
  const page = (mapped.page ?? response.orders?.page ?? response.page ?? params.page ?? 1) as number;
  const pageSize = (mapped.pageSize ?? response.orders?.page_size ?? response.page_size ?? params.pageSize ?? (orders.length || 0)) as number;
  const totalOrders = (mapped.totalOrders ?? response.orders?.total ?? orders.length) as number;
  const hasNext = Boolean(mapped.hasNext ?? response.orders?.has_next);
  const marketTimezone = mapped.marketTimezone ?? null;
  return {
    id,
    period,
    orders,
    page,
    pageSize,
    totalOrders,
    hasNext,
    marketTimezone
  };
});

export const loadStrategyPerformanceCharts = createAsyncThunk<
  {
    id: string;
    period: string;
    charts: StrategyPerformanceSnapshot['charts'];
  },
  {
    strategyId: string | number;
    period?: string;
  },
  { state: RootState }
>('strategies/loadPerformanceCharts', async (params, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法加载策略图表');
  }
  const { fetchStrategyPerformanceCharts } = await import('@services/strategyApi');
  const response = await fetchStrategyPerformanceCharts(token, params);
  // Ensure strategy_id/id is properly typed as string | number
  const strategyId = (response.strategy_id ?? response.id) as string | number;
  const id = normalizeStrategyId(strategyId);
  // Ensure period is a string, not an empty object
  const responsePeriod = typeof response.period === 'string' ? response.period : undefined;
  const paramsPeriod = typeof params.period === 'string' ? params.period : undefined;
  const period = responsePeriod ?? paramsPeriod ?? 'day';
  // Use the charts data directly from the response - it should already be in the correct format
  const charts = response.charts as StrategyPerformanceSnapshot['charts'];
  return { id, period, charts };
});

export const loadStrategyPerformanceCalendar = createAsyncThunk<
  {
    id: string;
    period: string;
    calendar: StrategyPerformanceSnapshot['calendar'];
  },
  {
    strategyId: string | number;
    period?: string;
  },
  { state: RootState }
>('strategies/loadPerformanceCalendar', async (params, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法加载策略日历');
  }
  const { fetchStrategyPerformanceCalendar } = await import('@services/strategyApi');
  const response = await fetchStrategyPerformanceCalendar(token, params);
  // Ensure strategy_id/id is properly typed as string | number
  const strategyId = (response.strategy_id ?? response.id) as string | number;
  const id = normalizeStrategyId(strategyId);
  // Ensure period is a string, not an empty object
  const responsePeriod = typeof response.period === 'string' ? response.period : undefined;
  const paramsPeriod = typeof params.period === 'string' ? params.period : undefined;
  const period = responsePeriod ?? paramsPeriod ?? 'day';
  // Use the calendar data directly from the response - it should already be in the correct format
  const calendar = response.calendar as StrategyPerformanceSnapshot['calendar'];
  return { id, period, calendar };
});

export const loadStrategyDetail = createAsyncThunk<
  { id: string; detail: StrategyDetailSummary; runtime: StrategyRuntimeDetail; risk: StrategyRiskSettings },
  { strategyId: string },
  { state: RootState, condition: (params: { strategyId: string }, api: { getState: () => RootState }) => boolean }
>('strategies/loadDetail', async ({ strategyId }, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法加载策略详情');
  }
  const snapshot = await getStrategyDetailSnapshot(token, strategyId);
  return { id: strategyId, detail: snapshot.detail, runtime: snapshot.runtime, risk: snapshot.risk };
}, {
  condition: (params, { getState }) => {
    const state = getState();
    const status = state.strategies.detailStatus[params.strategyId];
    if (status === 'loading') {
      return false;
    }
    return true;
  }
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

const TELEMETRY_FRESHNESS_WINDOW_MS = 15_000;

export const loadStrategyTelemetry = createAsyncThunk<
  {
    id: string;
    subscriptions: StrategySubscriptionStatusEntry[];
    signals: StrategySignalTimelineItem[];
    processingLog: StrategyProcessingLogEntry[];
    refreshedAt: string | null;
  },
  { strategyId: string | number },
  { state: RootState, condition: (params: { strategyId: string | number }, api: { getState: () => RootState }) => boolean }
>(
  'strategies/loadTelemetry',
  async ({ strategyId }, thunkAPI) => {
    const token = thunkAPI.getState().auth.token;
    if (!token) {
      throw new Error('缺少访问令牌，无法加载运行时遥测数据');
    }
    const telemetry = await getStrategyTelemetrySlices(token, strategyId);
    return {
      id: telemetry.strategyId,
      subscriptions: telemetry.subscriptions,
      signals: telemetry.signals,
      processingLog: telemetry.processingLog,
      refreshedAt: telemetry.refreshedAt
    };
  },
  {
    condition: (params, { getState }) => {
      const state = getState();
      const id = normalizeStrategyId(params.strategyId);
      const status = state.strategies.subscriptionStatusesStatus[id];
      if (status === 'loading') {
        return false;
      }
      const refreshedAt = state.strategies.telemetryRefreshedAt[id];
      if (!refreshedAt) {
        return true;
      }
      const refreshedAtMs = Date.parse(refreshedAt);
      if (Number.isNaN(refreshedAtMs)) {
        return true;
      }
      return Date.now() - refreshedAtMs > TELEMETRY_FRESHNESS_WINDOW_MS;
    }
  }
);

export const loadStrategyRiskLogs = createAsyncThunk<
  { id: string; logs: StrategyRiskLogEntry[] },
  StrategyRiskLogsParams,
  { state: RootState, condition: (params: StrategyRiskLogsParams, api: { getState: () => RootState }) => boolean }
>('strategies/loadRiskLogs', async (params, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法加载风险日志');
  }
  const result = await fetchStrategyRiskLogs(token, params);
  const id = normalizeStrategyId(result.strategyId);
  return { id, logs: result.entries };
}, {
  condition: (params, { getState }) => {
    const state = getState();
    const id = normalizeStrategyId(params.strategyId);
    const status = state.strategies.riskLogsStatus[id];
    if (status === 'loading') {
      return false;
    }
    return true;
  }
});

export const loadScannerMetadata = createAsyncThunk<
  ScannerMetadataPayload,
  void,
  { state: RootState }
>('strategies/loadScannerMetadata', async (_, thunkAPI) => {
  const token = ensureAuthToken(thunkAPI, '缺少访问令牌，无法加载扫描器元数据');
  return fetchScannerMetadata(token);
});

export const loadStrategyMetrics = createAsyncThunk<
  { id: string; metrics: StrategyMetricsSnapshot | null },
  StrategyMetricsParams,
  { state: RootState, condition: (params: StrategyMetricsParams, api: { getState: () => RootState }) => boolean }
>('strategies/loadMetrics', async (params, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法加载策略指标');
  }
  const metrics = await getStrategyMetricsSnapshot(token, params);
  const id = normalizeStrategyId(params.strategyId);
  return { id, metrics };
}, {
  condition: (params, { getState }) => {
    const state = getState();
    const id = normalizeStrategyId(params.strategyId);
    const existing = state.strategies.metrics[id];
    const periodMatches = existing?.period === params.period;
    if (periodMatches) {
      return false;
    }
    return true;
  }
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

export const saveScannerSchedule = createAsyncThunk<
  { id: string; detail: StrategyDetailSummary },
  ScannerScheduleUpdateParams,
  { state: RootState }
>('strategies/saveScannerSchedule', async (params, thunkAPI) => {
  const token = ensureAuthToken(thunkAPI, '缺少访问令牌，无法更新扫描调度');
  const detail = await updateScannerSchedule(token, params);
  const id = normalizeStrategyId(params.strategyId);
  return { id, detail };
});

export const saveScannerProfile = createAsyncThunk<
  { id: string; detail: StrategyDetailSummary },
  ScannerProfileUpdateParams,
  { state: RootState }
>('strategies/saveScannerProfile', async (params, thunkAPI) => {
  const token = ensureAuthToken(thunkAPI, '缺少访问令牌，无法更新扫描订阅配置');
  const detail = await updateScannerProfile(token, params);
  const id = normalizeStrategyId(params.strategyId);
  return { id, detail };
});

export const saveScannerChildConfig = createAsyncThunk<
  { id: string; detail: StrategyDetailSummary },
  ScannerChildConfigUpdateParams,
  { state: RootState }
>('strategies/saveScannerChildConfig', async (params, thunkAPI) => {
  const token = ensureAuthToken(thunkAPI, '缺少访问令牌，无法更新子策略配置');
  const detail = await updateScannerChildConfig(token, params);
  const id = normalizeStrategyId(params.strategyId);
  // 成功保存后，主动刷新 Scanner 概览以更新运行时展示（如子策略类型、最大数量、选择上限等）
  try {
    await thunkAPI.dispatch(
      loadScannerSelections({ strategyId: id })
    ).unwrap();
  } catch {
    // 刷新失败不影响保存成功的返回，交给 UI 的刷新按钮或后续轮询补齐
  }
  return { id, detail };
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
  const strategyKey = normalizeStrategyId(params.strategyId);
  const state = thunkAPI.getState();
  const detail = state.strategies.details[strategyKey] ?? null;
  const item = state.strategies.items.find((s) => s.id === strategyKey) ?? null;
  const strategyType = detail?.strategyType ?? item?.templateId ?? null;
  const isDomStrategy = typeof strategyType === 'string' && strategyType.startsWith('dom');

  const filteredParams: StrategyParameterUpdateParams = isDomStrategy
    ? {
        ...params,
        parameters: Object.fromEntries(
          Object.entries(params.parameters ?? {}).filter(([key]) => key !== 'scanner_selection')
        )
      }
    : params;

  const parameters = await updateStrategyParametersRequest(token, filteredParams);
  const id = strategyKey;
  return { id, parameters };
});

export const loadScannerChildren = createAsyncThunk<
  {
    id: string;
    children: ScannerChildRuntime[];
    parent: Record<string, unknown> | null;
    refreshedAt: string | null;
    total: number;
  },
  { strategyId: string },
  { state: RootState }
>('strategies/loadScannerChildren', async ({ strategyId }, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法加载子策略列表');
  }
  const snapshot = await getScannerChildrenSnapshot(token, strategyId);
  return {
    id: snapshot.id,
    children: snapshot.children,
    parent: snapshot.parent,
    refreshedAt: snapshot.refreshedAt ?? null,
    total: snapshot.total
  };
});

export const loadScannerSelections = createAsyncThunk<
  {
    id: string;
    runtime: ScannerRuntimeState | null;
    selections: ScannerSelectionLite[];
    overrides: string[];
    refreshedAt: string | null;
  },
  { strategyId: string },
  { state: RootState }
>('strategies/loadScannerSelections', async ({ strategyId }, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法加载扫描结果');
  }
  const snapshot = await getScannerSummarySnapshot(token, strategyId);
  const runtime = snapshot.runtime ?? null;
  const overrides = extractScannerOverrides(runtime);
  return {
    id: snapshot.id,
    runtime,
    selections: snapshot.selections ?? [],
    overrides,
    refreshedAt: snapshot.refreshedAt ?? null
  };
});

export const submitScannerOverrides = createAsyncThunk<
  {
    id: string;
    overrides: string[];
    children: ScannerChildRuntime[];
    parent: Record<string, unknown> | null;
    refreshedAt: string | null;
    total: number;
  },
  { strategyId: string; symbols: string[] },
  { state: RootState }
>('strategies/submitScannerOverrides', async ({ strategyId, symbols }, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法提交子策略覆盖列表');
  }
  const normalized = normalizeOverrideSymbols(symbols);
  const snapshot = await syncScannerChildrenRequest(token, {
    strategyId,
    symbols: normalized
  });
  return {
    id: snapshot.id,
    overrides: normalized,
    children: snapshot.children,
    parent: snapshot.parent,
    refreshedAt: snapshot.refreshedAt ?? null,
    total: snapshot.total
  };
});

export const runScannerChildStrategies = createAsyncThunk<
  {
    id: string;
    symbols: string[];
    children: ScannerChildRuntime[];
    parent: Record<string, unknown> | null;
    refreshedAt: string | null;
    total: number;
  },
  { strategyId: string; symbols: string[]; metadata?: Record<string, unknown> | null },
  { state: RootState }
>('strategies/runScannerChildStrategies', async ({ strategyId, symbols, metadata }, thunkAPI) => {
  const token = thunkAPI.getState().auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法启动子策略');
  }
  const normalizedSymbols = normalizeOverrideSymbols(symbols);
  if (!normalizedSymbols.length) {
    throw new Error('请选择至少一个标的后再运行子策略');
  }
  const snapshot = await runScannerChildStrategiesRequest(token, {
    strategyId,
    symbols: normalizedSymbols,
    metadata: metadata ?? null
  });
  return {
    id: snapshot.id,
    symbols: normalizedSymbols,
    children: snapshot.children,
    parent: snapshot.parent,
    refreshedAt: snapshot.refreshedAt ?? null,
    total: snapshot.total
  };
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

const normalizeOverrideSymbols = (symbols: string[]): string[] => {
  return Array.from(
    new Set(
      symbols
        .map((symbol) => symbol.trim())
        .filter((symbol) => Boolean(symbol))
        .map((symbol) => symbol.toUpperCase())
    )
  );
};

const extractScannerOverrides = (
  runtime: ScannerRuntimeState | null | undefined
): string[] => {
  if (!runtime) {
    return [];
  }
  const direct = runtime.overrides;
  if (Array.isArray(direct) && direct.length) {
    return normalizeOverrideSymbols(
      direct.filter((item): item is string => typeof item === 'string')
    );
  }
  const metadata = runtime.metadata;
  if (metadata && typeof metadata === 'object') {
    const candidates = ['overrides', 'override_symbols', 'overrideSymbols', 'symbols'];
    for (const key of candidates) {
      const value = (metadata as Record<string, unknown>)[key];
      if (!value) {
        continue;
      }
      if (typeof value === 'string') {
        const tokens = value
          .split(/[\s,]+/)
          .map((token) => token.trim())
          .filter((token) => Boolean(token));
        if (tokens.length) {
          return normalizeOverrideSymbols(tokens);
        }
      } else if (Array.isArray(value)) {
        const items = value
          .map((item) => {
            if (typeof item === 'string') {
              return item;
            }
            if (typeof item === 'number') {
              return String(item);
            }
            if (item && typeof item === 'object' && 'symbol' in (item as Record<string, unknown>)) {
              const symbolCandidate = (item as Record<string, unknown>).symbol;
              if (typeof symbolCandidate === 'string') {
                return symbolCandidate;
              }
            }
            return '';
          })
          .filter((entry): entry is string => Boolean(entry));
        if (items.length) {
          return normalizeOverrideSymbols(items);
        }
      }
    }
  }
  return [];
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
  try {
    const record = await startStrategyRequest(token, params);
    return mapRecordToItem(record);
  } catch (error) {
    let message = '启动策略失败';
    if (error instanceof StrategyApiError && error.message) {
      message = error.message;
    } else if (error instanceof Error && error.message) {
      message = error.message;
    }
    thunkAPI.dispatch(
      addToast({
        message: `启动策略失败：${message}`,
        variant: 'error',
        preventDuplicates: true
      })
    );
    throw error;
  }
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

export const resyncStrategySubscription = createAsyncThunk<
  { id: string; refreshed: boolean; message: string | null; strategy?: string | null },
  { strategyId: string | number },
  { state: RootState; rejectValue: string }
>('strategies/resyncSubscription', async ({ strategyId }, thunkAPI) => {
  try {
    const token = ensureAuthToken(thunkAPI, '缺少访问令牌，无法重新同步订阅');
    const id = normalizeStrategyId(strategyId);
    const response = await resyncStrategySubscriptionRequest(token, id);
    return {
      id,
      refreshed: response.refreshed,
      message: response.message ?? null,
      strategy: response.strategy ?? null
    };
  } catch (error) {
    let message = '重新同步策略订阅失败';
    if (error instanceof StrategyApiError && error.message) {
      message = error.message;
    } else if (error instanceof Error && error.message) {
      message = error.message;
    }
    return thunkAPI.rejectWithValue(message);
  }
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
