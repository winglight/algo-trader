import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState, type ComponentProps } from 'react';
import type {
  OptimizerPlan,
  OptimizerPlanCombinationAggregate,
  OptimizerPlanCombinationFieldValue,
  OptimizerPlanDetailReportView,
  OptimizerPlanDownloadReference,
  OptimizerPlanReport,
  OptimizerPlanReportChunkEntry
} from './types';
import type { OptimizerMetricSet } from '@features/optimizer/types';
import type { RequestStatus } from '@store/slices/optimizerSlice';
import { downloadOptimizerPlanDataset, fetchStreamedCombinationsPage } from '@services/optimizerApi';
import { useAppSelector } from '@store/hooks';
import { usePlanRangeStats } from './usePlanRangeStats';
import styles from './OptimizerPlanDetail.module.css';
import { buildReportChunkEntries } from './utils/chunks';

interface OptimizerPlanDetailProps {
  plan: OptimizerPlan | null;
  reportViews: OptimizerPlanDetailReportView[];
  reportsStatus: RequestStatus;
  runStatus: RequestStatus;
  stopTaskStatus?: RequestStatus;
  combinationAggregates: OptimizerPlanCombinationAggregate | null;
  combinationAggregatesStatus: RequestStatus;
  combinationAggregatesError?: string;
  onRefreshReports?: () => void;
  onRefreshCombinationAggregates?: (options?: CombinationAggregatesRequestOptions) => Promise<void> | void;
  onViewReports?: () => void;
  onStart?: () => void;
  onStop?: () => void;
  onRun?: () => void;
  onStopTask?: (taskId: string) => void;
  onDelete?: () => void;
  onEdit?: () => void;
}

interface CombinationAggregatesRequestOptions {
  page?: number;
  pageSize?: number;
  sortKey?: string;
  sortOrder?: 'asc' | 'desc';
}

const PAGE_SIZE = 10;

import CombinationTableRowsSsr from './OptimizerPlanCombinationTableRows';

const CombinationTableRowsLazy = lazy(() => import('./OptimizerPlanCombinationTableRows'));

const CombinationTableRows = (props: ComponentProps<typeof CombinationTableRowsSsr>) => {
  const isBrowser =
    typeof window !== 'undefined' && typeof (window as Window & typeof globalThis).document !== 'undefined';
  const isJsdom =
    typeof navigator !== 'undefined' && /jsdom/i.test((navigator as Navigator & { userAgent?: string }).userAgent ?? '');
  if (!isBrowser || isJsdom) {
    return <CombinationTableRowsSsr {...props} />;
  }
  return <CombinationTableRowsLazy {...props} />;
};

const formatTimestamp = (value: string | null): string => {
  if (!value) {
    return '—';
  }
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return value;
  }
  return date.toISOString();
};

const formatBaseParameters = (record: Record<string, unknown>): Array<[string, string]> => {
  return Object.entries(record).map(([key, value]) => [key, typeof value === 'object' ? JSON.stringify(value) : String(value)]);
};

interface FeatureParameterEntry {
  metric: string;
  entries: Array<[string, string]>;
}

const formatFeatureParameters = (
  record: OptimizerPlan['parameters']['features']
): FeatureParameterEntry[] => {
  return Object.entries(record).map(([metric, payload]) => ({
    metric,
    entries: Object.entries(payload).map(([key, value]) => [key, typeof value === 'object' ? JSON.stringify(value) : String(value)])
  }));
};

const COMPLETED_TASK_STATES = new Set([
  'completed',
  'finished',
  'success',
  'succeeded',
  'failed',
  'cancelled',
  'canceled',
  'stopped'
]);

const resolveReportState = (value: string | null | undefined): string => {
  if (typeof value !== 'string') {
    return '';
  }
  return value.trim().toLowerCase();
};

const normalizeFieldKey = (field: string): string => field.replace(/[^a-zA-Z0-9]/g, '').toLowerCase();

const FIELD_LABEL_MAP: Record<string, string> = {
  combinationindex: '组合',
  taskid: '任务',
  feature: '特征',
  score: '评分',
  sharperatio: 'S',
  totalreturn: 'R',
  maxdrawdown: 'D',
  hitrate: 'Acu',
  bestsharpe: '最佳夏普',
  bestmaxdrawdown: '最佳回撤',
  successfulcombinations: 'Count',
  testedcombinations: 'Eva',
  bestscore: 'Score',
  taskbestscore: 'B.Score',
  averagereturn: 'A.R',
  horizonaveragereturn: 'A.R',
  horizontotalreturn: 'R',
  horizonhitrate: 'Acu',
  horizonsharperatio: 'S',
  horizonmaxdrawdown: 'D',
  horizonscore: '评分',
  objective: '目标值',
  completedat: '完成时间'
};

const EXCLUDED_SUMMARY_FIELDS = new Set(['bestsharpe', 'bestmaxdrawdown']);

const formatFieldLabel = (field: string): string => {
  const normalized = normalizeFieldKey(field);
  if (FIELD_LABEL_MAP[normalized]) {
    return FIELD_LABEL_MAP[normalized];
  }
  const spaced = field
    .replace(/[_-]/g, ' ')
    .replace(/([a-z])([A-Z])/g, '$1 $2')
    .trim();
  if (spaced) {
    return spaced;
  }
  return field;
};

const toNumericValue = (value: OptimizerPlanCombinationFieldValue): number | null => {
  if (typeof value === 'number' && Number.isFinite(value)) {
    return value;
  }
  if (typeof value === 'string') {
    const parsed = Number.parseFloat(value);
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
};

const formatCombinationValue = (value: OptimizerPlanCombinationFieldValue): string => {
  if (value === null || value === undefined) {
    return '—';
  }
  if (typeof value === 'number') {
    if (Number.isInteger(value)) {
      return value.toString();
    }
    return value.toFixed(4);
  }
  if (typeof value === 'string') {
    return value;
  }
  return String(value);
};

const pickMetricValue = (
  source: Record<string, OptimizerPlanCombinationFieldValue>,
  candidates: string[],
  fallback = 0
): number => {
  for (const key of candidates) {
    const numeric = toNumericValue(source[key]);
    if (numeric !== null) {
      return numeric;
    }
  }
  return fallback;
};

const buildMetricSet = (
  source: Record<string, OptimizerPlanCombinationFieldValue>
): OptimizerMetricSet => ({
  sharpeRatio: pickMetricValue(source, ['sharpeRatio', 'sharpe_ratio', 'sharpe']),
  maxDrawdown: pickMetricValue(source, ['maxDrawdown', 'max_drawdown', 'drawdown']),
  totalReturn: pickMetricValue(source, ['totalReturn', 'total_return', 'return']),
  score: pickMetricValue(source, ['score'])
});

const formatStatNumber = (value: number | null): string => {
  return value != null && Number.isFinite(value) ? value.toLocaleString() : '--';
};

const formatStatBigInt = (value: bigint | null): string => {
  if (value == null) {
    return '--';
  }
  const text = value.toString();
  return text.replace(/\B(?=(\d{3})+(?!\d))/g, ',');
};

type CombinationSortState =
  | { type: 'metric'; field: string; direction: 'asc' | 'desc' }
  | { type: 'summary'; field: string; direction: 'asc' | 'desc' }
  | { type: 'horizon'; horizon: string; field: string; direction: 'asc' | 'desc' };

type CombinationSortCandidate =
  | { type: 'metric'; field: string }
  | { type: 'summary'; field: string }
  | { type: 'horizon'; horizon: string; field: string };

const buildSortKeyFromState = (state: CombinationSortState): string => {
  if (state.type === 'metric') {
    return `metrics.${state.field}`;
  }
  if (state.type === 'summary') {
    return `summary.${state.field}`;
  }
  return `horizons.${state.horizon}.${state.field}`;
};

const parseSortStateFromAggregate = (
  sortBy: string | null | undefined,
  sortOrder: 'asc' | 'desc'
): CombinationSortState | null => {
  if (!sortBy) {
    return null;
  }
  const normalized = sortBy.trim();
  if (!normalized) {
    return null;
  }
  if (normalized.startsWith('metrics.')) {
    const field = normalized.slice('metrics.'.length);
    return field ? { type: 'metric', field, direction: sortOrder } : null;
  }
  if (normalized.startsWith('summary.')) {
    const field = normalized.slice('summary.'.length);
    return field ? { type: 'summary', field, direction: sortOrder } : null;
  }
  if (normalized.startsWith('horizons.')) {
    const [, horizon, field] = normalized.split('.', 3);
    if (horizon && field) {
      return { type: 'horizon', horizon, field, direction: sortOrder };
    }
  }
  return null;
};

function OptimizerPlanDetail({
  plan,
  reportViews,
  reportsStatus,
  runStatus,
  stopTaskStatus = 'idle',
  combinationAggregates,
  combinationAggregatesStatus,
  combinationAggregatesError,
  onRefreshReports,
  onRefreshCombinationAggregates,
  onViewReports,
  onStart,
  onStop,
  onRun,
  onStopTask,
  onDelete,
  onEdit
}: OptimizerPlanDetailProps) {
  const token = useAppSelector((state) => state.auth?.token ?? null);
  const reports = useMemo(() => reportViews.map((view) => view.report), [reportViews]);
  const baseParameters = plan ? formatBaseParameters(plan.parameters.base) : [];
  const featureParameters = plan ? formatFeatureParameters(plan.parameters.features) : [];
  const isActive = plan?.isActive === true;
  const [isMetricsExpanded, setIsMetricsExpanded] = useState(false);
  const [isParametersExpanded, setIsParametersExpanded] = useState(false);
  const [isCombinationExpanded, setIsCombinationExpanded] = useState(false);
  const [tablePage, setTablePage] = useState(1);
  const [tablePageSize, setTablePageSize] = useState(PAGE_SIZE);
  const [tableSortState, setTableSortState] = useState<CombinationSortState | null>(null);
  const [hasRequestedCombinations, setHasRequestedCombinations] = useState(false);
  const [isTableLoading, setIsTableLoading] = useState(false);
  const [tableError, setTableError] = useState<string | null>(null);
  const [downloadBusyMap, setDownloadBusyMap] = useState<Record<string, boolean>>({});
  const [downloadErrorMap, setDownloadErrorMap] = useState<Record<string, string | null>>({});
  const [streamedCombinationAggregate, setStreamedCombinationAggregate] =
    useState<OptimizerPlanCombinationAggregate | null>(null);
  const lastStreamedCombinationRef = useRef<OptimizerPlanCombinationAggregate | null>(null);
  const combinationRequestAbortRef = useRef<AbortController | null>(null);
  const lastRequestedOptionsRef = useRef<CombinationAggregatesRequestOptions | null>(null);

  const {
    stats: rangeStats,
    domCoverageStatus: rangeCoverageStatus,
    domCoverageError: rangeCoverageError,
    refreshCoverage: refreshRangeCoverage
  } = usePlanRangeStats({
    token,
    symbol: plan?.symbol ?? '',
    startDate: plan?.startDate ?? null,
    endDate: plan?.endDate ?? null,
    baseMetrics: plan?.baseMetrics ?? [],
    featureMetrics: plan?.featureMetrics ?? [],
    baseParameters: plan?.parameters.base ?? null,
    featureParameters: plan?.parameters.features ?? null,
    context: 'detail',
    autoConfirm: Boolean(plan?.id)
  });

  const activeReport = reports.find((report) => {
    const normalized = resolveReportState(report.state);
    if (COMPLETED_TASK_STATES.has(normalized)) {
      return false;
    }
    if (normalized === 'stopping') {
      return true;
    }
    return report.completedAt == null;
  });

  const planDownload = useMemo(() => {
    const activeView = reportViews.find((view) => view.report.taskId === activeReport?.taskId);
    if (activeView?.effectiveDownload?.uri) {
      return activeView.effectiveDownload;
    }
    for (const view of reportViews) {
      if (view.effectiveDownload?.uri) {
        return view.effectiveDownload;
      }
      const chunkWithDownload = view.chunks.find((chunk) => chunk.download?.uri);
      if (chunkWithDownload?.download?.uri) {
        return chunkWithDownload.download;
      }
    }
    return null;
  }, [activeReport?.taskId, reportViews]);

  const useStreamedCombinations = Boolean(token && planDownload?.uri);
  const previousPlanKeyRef = useRef<string | null>(
    planDownload ? `${planDownload.uri ?? ''}|${planDownload.id ?? ''}` : null
  );

  useEffect(() => {
    const nextKey = planDownload ? `${planDownload.uri ?? ''}|${planDownload.id ?? ''}` : null;
    if (previousPlanKeyRef.current === nextKey) {
      return;
    }
    previousPlanKeyRef.current = nextKey;
    if (!planDownload?.uri) {
      setStreamedCombinationAggregate(null);
      lastStreamedCombinationRef.current = null;
      return;
    }
    setStreamedCombinationAggregate(null);
  }, [planDownload]);

  useEffect(() => {
    setIsMetricsExpanded(false);
    setIsParametersExpanded(false);
    setIsCombinationExpanded(false);
    setTablePage(1);
    setTablePageSize(PAGE_SIZE);
    setTableSortState(null);
    setHasRequestedCombinations(false);
    setIsTableLoading(false);
    setTableError(null);
    setDownloadBusyMap({});
    setDownloadErrorMap({});
    setStreamedCombinationAggregate(null);
    lastStreamedCombinationRef.current = null;
    combinationRequestAbortRef.current?.abort();
    combinationRequestAbortRef.current = null;
    lastRequestedOptionsRef.current = null;
    previousPlanKeyRef.current = planDownload
      ? `${planDownload.uri ?? ''}|${planDownload.id ?? ''}`
      : null;
  }, [plan?.id, planDownload]);

  useEffect(() => {
    return () => {
      combinationRequestAbortRef.current?.abort();
    };
  }, []);

  const effectiveCombinationAggregate = useMemo(() => {
    if (useStreamedCombinations) {
      return streamedCombinationAggregate ?? lastStreamedCombinationRef.current ?? combinationAggregates ?? null;
    }
    return combinationAggregates ?? null;
  }, [combinationAggregates, streamedCombinationAggregate, useStreamedCombinations]);

  useEffect(() => {
    if (!effectiveCombinationAggregate) {
      return;
    }
    const limit = effectiveCombinationAggregate.limit > 0 ? effectiveCombinationAggregate.limit : tablePageSize;
    if (limit !== tablePageSize) {
      setTablePageSize(limit);
    }
    const nextPage = limit > 0 ? Math.floor(effectiveCombinationAggregate.offset / limit) + 1 : 1;
    if (Number.isFinite(nextPage) && nextPage > 0 && nextPage !== tablePage) {
      setTablePage(nextPage);
    }
    const nextSort = parseSortStateFromAggregate(
      effectiveCombinationAggregate.sortBy,
      effectiveCombinationAggregate.sortOrder
    );
    if (nextSort) {
      const currentKey = tableSortState ? buildSortKeyFromState(tableSortState) : null;
      const nextKey = buildSortKeyFromState(nextSort);
      if (!tableSortState || currentKey !== nextKey || tableSortState.direction !== nextSort.direction) {
        setTableSortState(nextSort);
      }
    }
  }, [effectiveCombinationAggregate, tablePage, tablePageSize, tableSortState]);

  useEffect(() => {
    if (useStreamedCombinations) {
      return;
    }
    if (!hasRequestedCombinations && combinationAggregatesStatus === 'idle') {
      return;
    }
    if (combinationAggregatesStatus === 'loading') {
      setIsTableLoading(true);
      setTableError(null);
    } else if (combinationAggregatesStatus === 'failed') {
      setIsTableLoading(false);
      setTableError(combinationAggregatesError ?? '加载组合结果失败');
    } else if (combinationAggregatesStatus === 'succeeded') {
      setIsTableLoading(false);
      setTableError(null);
    }
  }, [
    combinationAggregatesStatus,
    combinationAggregatesError,
    hasRequestedCombinations,
    useStreamedCombinations
  ]);

  const buildCurrentRequestOptions = useCallback((): CombinationAggregatesRequestOptions => {
    const sortKey = tableSortState ? buildSortKeyFromState(tableSortState) : undefined;
    return {
      page: tablePage,
      pageSize: tablePageSize,
      sortKey,
      sortOrder: tableSortState?.direction ?? undefined
    };
  }, [tablePage, tablePageSize, tableSortState]);

  const requestCombinationAggregates = useCallback(
    (options?: CombinationAggregatesRequestOptions) => {
      const base = buildCurrentRequestOptions();
      const payload: CombinationAggregatesRequestOptions = {
        ...base,
        ...options,
        page: options?.page ?? base.page,
        pageSize: options?.pageSize ?? base.pageSize,
        sortKey: options?.sortKey ?? base.sortKey,
        sortOrder: options?.sortOrder ?? base.sortOrder
      };
      lastRequestedOptionsRef.current = payload;
      setHasRequestedCombinations(true);
      if (payload.page && payload.page !== tablePage) {
        setTablePage(payload.page);
      }
      if (payload.pageSize && payload.pageSize !== tablePageSize) {
        setTablePageSize(payload.pageSize);
      }
      setTableError(null);

      if (useStreamedCombinations) {
        if (!token || !planDownload?.uri) {
          setIsTableLoading(false);
          setTableError('缺少可查询的组合数据地址');
          return Promise.resolve();
        }
        setIsTableLoading(true);
        combinationRequestAbortRef.current?.abort();
        const controller = new AbortController();
        combinationRequestAbortRef.current = controller;
        const limit = payload.pageSize;
        const offset =
          payload.page && payload.pageSize
            ? (Math.max(1, payload.page) - 1) * Math.max(1, payload.pageSize)
            : payload.page === 1
              ? 0
              : undefined;
        return fetchStreamedCombinationsPage(token, planDownload.uri, {
          limit,
          offset,
          sortBy: payload.sortKey,
          order: payload.sortOrder,
          downloadId: planDownload.id ?? undefined,
          signal: controller.signal
        })
          .then((result) => {
            setStreamedCombinationAggregate(result);
            lastStreamedCombinationRef.current = result;
            setIsTableLoading(false);
            setTableError(null);
            if (combinationRequestAbortRef.current === controller) {
              combinationRequestAbortRef.current = null;
            }
          })
          .catch((error) => {
            if (error instanceof DOMException && error.name === 'AbortError') {
              if (combinationRequestAbortRef.current === controller) {
                combinationRequestAbortRef.current = null;
              }
              return;
            }
            setIsTableLoading(false);
            const message = error instanceof Error ? error.message : '加载组合结果失败';
            setTableError(message);
            if (combinationRequestAbortRef.current === controller) {
              combinationRequestAbortRef.current = null;
            }
            throw error;
          });
      }

      if (!onRefreshCombinationAggregates) {
        setIsTableLoading(false);
        return Promise.resolve();
      }

      setIsTableLoading(true);
      try {
        const result = onRefreshCombinationAggregates(payload);
        if (result && typeof (result as Promise<unknown>).then === 'function') {
          return (result as Promise<unknown>).then(() => undefined);
        }
        return Promise.resolve();
      } catch (error) {
        setIsTableLoading(false);
        setTableError(error instanceof Error ? error.message : '加载组合结果失败');
        return Promise.reject(error);
      }
    },
    [
      buildCurrentRequestOptions,
      onRefreshCombinationAggregates,
      planDownload,
      tablePage,
      tablePageSize,
      token,
      useStreamedCombinations
    ]
  );

  const combinationEntries = effectiveCombinationAggregate?.entries ?? [];
  const displayCombinationEntries = useMemo(() => {
    if (!tableSortState) {
      return combinationEntries;
    }
    const entries = [...combinationEntries];
    const direction = tableSortState.direction === 'asc' ? 1 : -1;
    const resolveValue = (entry: OptimizerPlanCombinationAggregate['entries'][number]) => {
      if (tableSortState.type === 'metric') {
        if (tableSortState.field === 'score') {
          return entry.score ?? null;
        }
        return entry.metrics[tableSortState.field] ?? null;
      }
      if (tableSortState.type === 'summary') {
        return entry.summary[tableSortState.field] ?? null;
      }
      const horizonMetrics = entry.horizons[tableSortState.horizon] ?? {};
      return horizonMetrics[tableSortState.field] ?? null;
    };
    entries.sort((a, b) => {
      const left = toNumericValue(resolveValue(a)) ?? Number.NEGATIVE_INFINITY;
      const right = toNumericValue(resolveValue(b)) ?? Number.NEGATIVE_INFINITY;
      if (left === right) {
        return 0;
      }
      return direction * (left - right);
    });
    return entries;
  }, [combinationEntries, tableSortState]);
  const metricFields = effectiveCombinationAggregate?.metrics ?? [];
  const rawSummaryFields = effectiveCombinationAggregate?.summaryFields ?? [];
  const horizonFieldMap = effectiveCombinationAggregate?.horizonFields ?? {};
  const horizonKeys = useMemo(() => {
    return Object.keys(horizonFieldMap)
      .filter((key) => Array.isArray(horizonFieldMap[key]) && horizonFieldMap[key].length > 0)
      .sort((a, b) => a.localeCompare(b, 'en', { numeric: true, sensitivity: 'base' }));
  }, [horizonFieldMap]);
  const summaryFields = useMemo(() => {
    return rawSummaryFields.filter((field) => !EXCLUDED_SUMMARY_FIELDS.has(normalizeFieldKey(field)));
  }, [rawSummaryFields]);

  const handleToggleMetrics = () => {
    setIsMetricsExpanded((previous) => !previous);
  };

  const handleToggleParameters = () => {
    setIsParametersExpanded((previous) => !previous);
  };

  const handleToggleCombination = () => {
    setIsCombinationExpanded((previous) => {
      const next = !previous;
      if (!previous && !hasRequestedCombinations) {
        void requestCombinationAggregates(buildCurrentRequestOptions());
      }
      return next;
    });
  };

  const activeTaskId = activeReport?.taskId ?? null;
  const hasActiveTask = Boolean(activeTaskId);
  const canStopTask = hasActiveTask && typeof onStopTask === 'function';
  const canRunTask = typeof onRun === 'function';

  const canToggleActivation = Boolean(
    plan && (isActive ? typeof onStop === 'function' : typeof onStart === 'function')
  );

  const handleToggleActivation = () => {
    if (!plan || !canToggleActivation) {
      return;
    }
    if (isActive) {
      onStop?.();
      return;
    }
    onStart?.();
  };

  const handlePrimaryAction = () => {
    if (!plan) {
      return;
    }
    if (hasActiveTask) {
      if (activeTaskId && canStopTask) {
        onStopTask?.(activeTaskId);
      }
      return;
    }
    if (canRunTask) {
      onRun?.();
    }
  };

  const isRunPending = runStatus === 'loading';
  const isStopTaskPending = stopTaskStatus === 'loading';
  const primaryButtonDisabled = hasActiveTask
    ? isStopTaskPending || !canStopTask
    : isRunPending || !canRunTask;
  const primaryButtonLabel = hasActiveTask
    ? isStopTaskPending
      ? '停止中...'
      : '停止任务'
    : isRunPending
      ? '执行中...'
      : '立即执行';

  const taskStatusMessage = hasActiveTask
    ? stopTaskStatus === 'failed'
      ? '停止任务失败'
      : stopTaskStatus === 'succeeded'
        ? '停止请求已发送'
        : '任务运行中'
    : runStatus === 'failed'
      ? '执行任务失败'
      : undefined;

  const chunkSourceReport = useMemo(() => {
    if (activeReport) {
      return activeReport;
    }
    for (const item of reports) {
      if (buildReportChunkEntries(item).length > 0) {
        return item;
      }
    }
    return null;
  }, [activeReport, reports]);

  const chunkEntries = useMemo<OptimizerPlanReportChunkEntry[]>(() => {
    if (!chunkSourceReport) {
      return [];
    }
    return buildReportChunkEntries(chunkSourceReport);
  }, [chunkSourceReport]);

  const latestCompletion = useMemo(() => {
    let latest: string | null = null;
    combinationEntries.forEach((entry) => {
      if (entry.completedAt) {
        if (!latest) {
          latest = entry.completedAt;
          return;
        }
        const currentTime = new Date(entry.completedAt).getTime();
        const latestTime = new Date(latest).getTime();
        if (Number.isFinite(currentTime) && (!Number.isFinite(latestTime) || currentTime > latestTime)) {
          latest = entry.completedAt;
        }
      }
    });
    return latest;
  }, [combinationEntries]);

  const hasCombinationAggregates = combinationEntries.length > 0;
  const isSummaryLoading = isTableLoading;
  const isSummaryFailed = Boolean(tableError);

  const buildDownloadBusyKey = (
    scope: 'plan' | 'chunk',
    format: 'json' | 'csv',
    index?: number | null
  ): string => (scope === 'plan' ? `plan-${format}` : `chunk-${index ?? 'unknown'}-${format}`);

  const buildDownloadScopeKey = (scope: 'plan' | 'chunk', index?: number | null): string =>
    scope === 'plan' ? 'plan' : `chunk-${index ?? 'unknown'}`;

  const handleDownloadDataset = async ({
    scope,
    format,
    download,
    chunkIndex
  }: {
    scope: 'plan' | 'chunk';
    format: 'json' | 'csv';
    download: OptimizerPlanDownloadReference | null;
    chunkIndex?: number;
  }) => {
    if (!plan) {
      return;
    }
    const effectiveDownload = download ?? null;
    const downloadChunk = effectiveDownload?.chunk ?? chunkIndex ?? null;
    const scopeKey = buildDownloadScopeKey(scope, downloadChunk);
    if (!effectiveDownload?.uri) {
      setDownloadErrorMap((previous) => ({ ...previous, [scopeKey]: '无可下载的数据' }));
      return;
    }
    if (!token) {
      setDownloadErrorMap((previous) => ({ ...previous, [scopeKey]: '缺少访问令牌' }));
      return;
    }
    const busyKey = buildDownloadBusyKey(scope, format, downloadChunk);
    setDownloadBusyMap((previous) => ({ ...previous, [busyKey]: true }));
    setDownloadErrorMap((previous) => ({ ...previous, [scopeKey]: null }));
    try {
      const result = await downloadOptimizerPlanDataset(token, effectiveDownload, {
        format,
        chunk: scope === 'chunk' ? downloadChunk ?? undefined : undefined
      });
      const blobUrl = URL.createObjectURL(result.blob);
      const link = document.createElement('a');
      link.href = blobUrl;
      const fallbackName =
        result.filename ??
        `${plan.id}-${scope === 'plan' ? 'combinations' : `chunk-${downloadChunk ?? 'all'}`}.${
          format === 'csv' ? 'csv' : 'json'
        }`;
      link.download = fallbackName;
      document.body.appendChild(link);
      link.click();
      link.remove();
      URL.revokeObjectURL(blobUrl);
      if (scope === 'chunk') {
        void requestCombinationAggregates(lastRequestedOptionsRef.current ?? buildCurrentRequestOptions());
      }
    } catch (error) {
      const message = error instanceof Error ? error.message : '下载失败';
      setDownloadErrorMap((previous) => ({ ...previous, [scopeKey]: message }));
    } finally {
      setDownloadBusyMap((previous) => ({ ...previous, [busyKey]: false }));
    }
  };

  const planDownloadRef = planDownload ?? null;
  const planJsonBusy = Boolean(downloadBusyMap[buildDownloadBusyKey('plan', 'json')]);
  const planCsvBusy = Boolean(downloadBusyMap[buildDownloadBusyKey('plan', 'csv')]);
  const planDownloadError = downloadErrorMap[buildDownloadScopeKey('plan')] ?? null;

  const handleSort = (candidate: CombinationSortCandidate) => {
    const current = tableSortState;
    let next: CombinationSortState;
    if (
      current &&
      current.type === candidate.type &&
      (candidate.type === 'horizon'
        ? current.type === 'horizon' &&
          current.horizon === candidate.horizon &&
          current.field === candidate.field
        : current.type !== 'horizon' && current.field === candidate.field)
    ) {
      next = { ...current, direction: current.direction === 'asc' ? 'desc' : 'asc' };
    } else if (candidate.type === 'metric') {
      next = { type: 'metric', field: candidate.field, direction: 'desc' };
    } else if (candidate.type === 'summary') {
      next = { type: 'summary', field: candidate.field, direction: 'desc' };
    } else {
      next = { type: 'horizon', horizon: candidate.horizon, field: candidate.field, direction: 'desc' };
    }
    setTableSortState(next);
    void requestCombinationAggregates({
      page: 1,
      pageSize: tablePageSize,
      sortKey: buildSortKeyFromState(next),
      sortOrder: next.direction
    });
  };

  const totalCombinations = effectiveCombinationAggregate?.total ?? 0;
  const remoteLimit = effectiveCombinationAggregate?.limit ?? tablePageSize;
  const remoteOffset = effectiveCombinationAggregate?.offset ?? (tablePage - 1) * tablePageSize;
  const displayPage = remoteLimit > 0 ? Math.floor(remoteOffset / remoteLimit) + 1 : tablePage;
  const totalPages = remoteLimit > 0 ? Math.ceil(totalCombinations / remoteLimit) : 0;
  const pageStartItem = totalCombinations === 0 ? 0 : Math.min(totalCombinations, remoteOffset + 1);
  const pageEndItem = totalCombinations === 0
    ? 0
    : Math.min(totalCombinations, remoteOffset + combinationEntries.length);
  const canGoPrevious = displayPage > 1;
  const canGoNext = totalPages > 0 && displayPage < totalPages;

  const displayPageSize = remoteLimit > 0 ? remoteLimit : tablePageSize;
  const safeDisplayPage = totalPages > 0 ? Math.min(displayPage, totalPages) : 0;

  const overviewCards = useMemo(
    () => [
      {
        label: '组合总数',
        value: formatStatNumber(totalCombinations),
        hint: latestCompletion ? `最近完成：${formatTimestamp(latestCompletion)}` : undefined
      },
      {
        label: '当前页',
        value: totalPages > 0 ? `第 ${safeDisplayPage} / ${totalPages} 页` : '—',
        hint: totalCombinations > 0 ? `偏移 ${formatStatNumber(remoteOffset)}` : undefined
      },
      {
        label: '每页条数',
        value: formatStatNumber(displayPageSize),
        hint: `已加载 ${formatStatNumber(combinationEntries.length)} 条`
      }
    ],
    [
      combinationEntries.length,
      displayPageSize,
      latestCompletion,
      remoteOffset,
      safeDisplayPage,
      totalCombinations,
      totalPages
    ]
  );

  const tableColumnCount = useMemo(() => {
    const horizonColumns = horizonKeys.reduce((count, key) => {
      const fields = horizonFieldMap[key] ?? [];
      return count + fields.length;
    }, 0);
    return 2 + metricFields.length + summaryFields.length + horizonColumns;
  }, [horizonFieldMap, horizonKeys, metricFields.length, summaryFields.length]);

  const isActiveSort = (candidate: CombinationSortCandidate) => {
    if (!tableSortState) {
      return false;
    }
    if (candidate.type !== tableSortState.type) {
      return false;
    }
    if (candidate.type === 'horizon' && tableSortState.type === 'horizon') {
      return candidate.horizon === tableSortState.horizon && candidate.field === tableSortState.field;
    }
    if (candidate.type !== 'horizon' && tableSortState.type !== 'horizon') {
      return candidate.field === tableSortState.field;
    }
    return false;
  };

  const renderSortIndicator = (candidate: CombinationSortCandidate) => {
    if (!isActiveSort(candidate) || !tableSortState) {
      return <span className={styles.sortIndicator} aria-hidden>↕</span>;
    }
    return (
      <span className={styles.sortIndicator} aria-hidden>
        {tableSortState.direction === 'asc' ? '↑' : '↓'}
      </span>
    );
  };

  const handlePageChange = (nextPage: number) => {
    const normalized = Math.max(1, nextPage);
    void requestCombinationAggregates({
      page: normalized,
      pageSize: tablePageSize
    });
  };

  const handleRefreshCombinationData = () => {
    const payload = lastRequestedOptionsRef.current ?? buildCurrentRequestOptions();
    void requestCombinationAggregates(payload);
  };

  const formatChunkStatusLabel = (status: OptimizerPlanReportChunkEntry['status']): string => {
    switch (status) {
      case 'completed':
        return '已完成';
      case 'running':
        return '运行中';
      default:
        return '等待中';
    }
  };

  const resolveChunkStatusTone = (
    status: OptimizerPlanReportChunkEntry['status']
  ): 'completed' | 'running' | 'pending' => {
    if (status === 'completed') {
      return 'completed';
    }
    if (status === 'running') {
      return 'running';
    }
    return 'pending';
  };

  const formatChunkPercent = (value: number | null): string => {
    if (value === null || value === undefined || Number.isNaN(value)) {
      return '—';
    }
    if (!Number.isFinite(value)) {
      return '—';
    }
    if (value <= 0 || value >= 100) {
      return `${Math.round(value)}%`;
    }
    return `${value.toFixed(1)}%`;
  };

  return (
    <div className={styles.wrapper}>
      {!plan ? (
        <p className={styles.empty}>请选择左侧计划查看详情，或创建新的计划。</p>
      ) : (
        <div className={styles.content}>
          <div className={styles.header}>
            <div>
              <h2 className={styles.title}>{plan.name}</h2>
              <p className={styles.subtitle}>标的：{plan.symbol} · 算法：{plan.algorithm}</p>
            </div>
            <div className={styles.actions}>
              <button type="button" onClick={onEdit} className={styles.actionButton}>
                编辑
              </button>
              {canToggleActivation ? (
                <button type="button" onClick={handleToggleActivation} className={styles.actionButton}>
                  {isActive ? '停止' : '启动'}
                </button>
              ) : null}
              <button
                type="button"
                onClick={handlePrimaryAction}
                className={styles.primaryButton}
                disabled={primaryButtonDisabled || !plan}
              >
                {primaryButtonLabel}
              </button>
              <button type="button" onClick={onDelete} className={styles.dangerButton}>
                删除
              </button>
            </div>
            {taskStatusMessage ? <p className={styles.statusMessage}>{taskStatusMessage}</p> : null}
          </div>

          <section className={styles.section}>
            <h3 className={styles.sectionTitle}>调度设置</h3>
            <dl className={styles.definitionList}>
              <div>
                <dt>运行频率</dt>
                <dd>{plan.frequencyMinutes ? `${plan.frequencyMinutes} 分钟/次` : '手动触发'}</dd>
              </div>
              <div>
                <dt>迭代次数</dt>
                <dd>{plan.iterations ?? '默认'}</dd>
              </div>
              <div>
                <dt>回测区间</dt>
                <dd>
                  {plan.startDate ?? '—'} 至 {plan.endDate ?? '—'}
                </dd>
              </div>
              <div>
                <dt>创建时间</dt>
                <dd>{formatTimestamp(plan.createdAt)}</dd>
              </div>
              <div>
                <dt>最近更新</dt>
                <dd>{formatTimestamp(plan.updatedAt)}</dd>
              </div>
              <div>
                <dt>最近运行</dt>
                <dd>{formatTimestamp(plan.lastRunAt)}</dd>
              </div>
            </dl>
          </section>

          <section className={styles.section}>
            <div className={styles.sectionHeader}>
              <h3 className={styles.sectionTitle}>区间统计</h3>
              <div className={styles.sectionActions}>
                <button
                  type="button"
                  className={styles.actionButton}
                  onClick={() => refreshRangeCoverage()}
                  disabled={rangeCoverageStatus === 'loading' || !plan}
                >
                  刷新覆盖
                </button>
                <span className={styles.statusLabel}>
                  {rangeCoverageStatus === 'loading'
                    ? '加载中...'
                    : rangeCoverageStatus === 'failed' && rangeCoverageError
                      ? '加载失败'
                      : ''}
                </span>
              </div>
            </div>
            <div className={styles.statsGrid}>
              <div className={styles.statsItem}>
                <span className={styles.statsLabel}>区间长度</span>
                <span className={styles.statsValue}>
                  {rangeStats.rangeDays !== null ? `${formatStatNumber(rangeStats.rangeDays)} 天` : '—'}
                </span>
                <span className={styles.statsHint}>
                  {plan.startDate && plan.endDate
                    ? `${plan.startDate} ~ ${plan.endDate}`
                    : '等待有效日期'}
                </span>
              </div>
              <div className={styles.statsItem}>
                <span className={styles.statsLabel}>样本量预估</span>
                <span className={styles.statsValue}>
                  {rangeStats.samples !== null ? formatStatNumber(rangeStats.samples) : '—'}
                </span>
                <span className={styles.statsHint}>
                  {rangeStats.overlapRatio !== null
                    ? `覆盖率 ${(rangeStats.overlapRatio * 100).toFixed(1)}%`
                    : '等待 DOM 覆盖结果'}
                </span>
              </div>
              <div className={styles.statsItem}>
                <span className={styles.statsLabel}>指标数量</span>
                <span className={styles.statsValue}>{formatStatNumber(rangeStats.totalMetricCount)}</span>
                <span className={styles.statsHint}>
                  基础 {formatStatNumber(rangeStats.baseMetricCount)} / 特征 {formatStatNumber(rangeStats.featureMetricCount)}
                </span>
              </div>
              <div className={styles.statsItem}>
                <span className={styles.statsLabel}>参数组合</span>
                <span className={styles.statsValue}>
                  {rangeStats.combinationCount !== null ? formatStatBigInt(rangeStats.combinationCount) : '—'}
                </span>
                <span className={styles.statsHint}>
                  {rangeStats.parameterDimension > 0
                    ? `参数维度 ${formatStatNumber(rangeStats.parameterDimension)}`
                    : '等待有效参数 JSON'}
                </span>
              </div>
            </div>
            {rangeStats.statusMessages.length ? (
              <div className={styles.statusList}>
                {rangeStats.statusMessages.map((message, index) => (
                  <p
                    // eslint-disable-next-line react/no-array-index-key
                    key={`${message.type}-${index}`}
                    className={
                      message.type === 'error'
                        ? styles.statusError
                        : message.type === 'warning'
                        ? styles.statusWarning
                        : styles.statusInfo
                    }
                  >
                    {message.text}
                  </p>
                ))}
              </div>
            ) : null}
          </section>

          <section className={styles.section}>
            <button
              type="button"
              className={styles.sectionToggle}
              onClick={handleToggleMetrics}
              aria-expanded={isMetricsExpanded}
              aria-controls={plan ? `metrics-config-${plan.id}` : 'metrics-config'}
            >
              <span className={`${styles.sectionTitle} ${styles.sectionToggleTitle}`}>指标配置</span>
              <span
                className={`${styles.sectionToggleIcon} ${isMetricsExpanded ? styles.sectionToggleIconOpen : ''}`}
                aria-hidden
              />
            </button>
            <div
              id={plan ? `metrics-config-${plan.id}` : 'metrics-config'}
              className={`${styles.metricsContent} ${isMetricsExpanded ? styles.metricsExpanded : styles.metricsCollapsed}`}
            >
              <div className={styles.metrics}>
                <div>
                  <h4>基础指标</h4>
                  <ul>
                    {plan.baseMetrics.length === 0
                      ? <li>未设置</li>
                      : plan.baseMetrics.map((metric) => <li key={metric}>{metric}</li>)}
                  </ul>
                </div>
                <div>
                  <h4>特征指标</h4>
                  <ul>
                    {plan.featureMetrics.length === 0
                      ? <li>未设置</li>
                      : plan.featureMetrics.map((metric) => <li key={metric}>{metric}</li>)}
                  </ul>
                </div>
              </div>
            </div>
          </section>

          <section className={styles.section}>
            <button
              type="button"
              className={styles.sectionToggle}
              onClick={handleToggleParameters}
              aria-expanded={isParametersExpanded}
              aria-controls={plan ? `parameters-config-${plan.id}` : 'parameters-config'}
            >
              <span className={`${styles.sectionTitle} ${styles.sectionToggleTitle}`}>参数</span>
              <span
                className={`${styles.sectionToggleIcon} ${
                  isParametersExpanded ? styles.sectionToggleIconOpen : ''
                }`}
                aria-hidden
              />
            </button>
            <div
              id={plan ? `parameters-config-${plan.id}` : 'parameters-config'}
              className={`${styles.parametersContent} ${
                isParametersExpanded ? styles.parametersExpanded : styles.parametersCollapsed
              }`}
            >
              <div className={styles.parameterGroups}>
                <div>
                  <h4 className={styles.parameterHeading}>基础参数</h4>
                  {baseParameters.length === 0 ? (
                    <p className={styles.placeholder}>暂无基础参数覆盖。</p>
                  ) : (
                    <ul className={styles.parameters}>
                      {baseParameters.map(([key, value]) => (
                        <li key={key}>
                          <span className={styles.paramKey}>{key}</span>
                          <span className={styles.paramValue}>{value}</span>
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
                <div>
                  <h4 className={styles.parameterHeading}>特征参数</h4>
                  {featureParameters.length === 0 ? (
                    <p className={styles.placeholder}>暂无特征参数覆盖。</p>
                  ) : (
                    <div className={styles.featureParameters}>
                      {featureParameters.map((feature) => (
                        <div key={feature.metric} className={styles.featureBlock}>
                          <h5 className={styles.featureTitle}>{feature.metric}</h5>
                          {feature.entries.length === 0 ? (
                            <p className={styles.placeholder}>暂无参数覆盖。</p>
                          ) : (
                            <ul className={styles.parameters}>
                              {feature.entries.map(([key, value]) => (
                                <li key={`${feature.metric}-${key}`}>
                                  <span className={styles.paramKey}>{key}</span>
                                  <span className={styles.paramValue}>{value}</span>
                                </li>
                              ))}
                            </ul>
                          )}
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              </div>
            </div>
          </section>

          <section className={styles.section}>
            <div className={styles.sectionHeader}>
              <h3 className={styles.sectionTitle}>最近执行记录</h3>
              <div className={styles.sectionActions}>
                <button type="button" className={styles.actionButton} onClick={onViewReports}>
                  查看报告/执行记录
                </button>
                <button type="button" className={styles.actionButton} onClick={onRefreshReports}>
                  刷新
                </button>
                <span className={styles.statusLabel}>
                  {reportsStatus === 'loading'
                    ? '加载中'
                    : reportsStatus === 'failed'
                      ? '加载失败'
                      : `${reports.length} 条记录`}
                </span>
              </div>
            </div>
            {reports.length === 0 ? (
              <p className={styles.placeholder}>暂无执行记录，请先运行该计划。</p>
            ) : (
              <div className={styles.reportsWrapper}>
                <table className={styles.reportsTable}>
                  <thead>
                    <tr>
                      <th>任务 ID</th>
                      <th>状态</th>
                      <th>创建时间</th>
                      <th>完成时间</th>
                    </tr>
                  </thead>
                  <tbody>
                    {reports.map((report) => (
                      <tr key={report.taskId}>
                        <td>{report.taskId}</td>
                        <td>{report.state}</td>
                        <td>{formatTimestamp(report.createdAt)}</td>
                        <td>{formatTimestamp(report.completedAt)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </section>

          <section className={styles.section}>
            <div className={styles.sectionHeader}>
              <button
                type="button"
                className={styles.sectionToggle}
                onClick={handleToggleCombination}
                aria-expanded={isCombinationExpanded}
                aria-controls={plan ? `combination-results-${plan.id}` : 'combination-results'}
              >
                <span className={`${styles.sectionTitle} ${styles.sectionToggleTitle}`}>组合结果</span>
                <span
                  className={`${styles.sectionToggleIcon} ${
                    isCombinationExpanded ? styles.sectionToggleIconOpen : ''
                  }`}
                  aria-hidden
                />
              </button>
              <div className={styles.sectionActions}>
                <button
                  type="button"
                  className={styles.actionButton}
                  onClick={handleRefreshCombinationData}
                  disabled={isSummaryLoading || !onRefreshCombinationAggregates}
                >
                  {isSummaryLoading ? '加载中...' : '刷新'}
                </button>
                <button
                  type="button"
                  className={`${styles.actionButton} ${styles.downloadButton}`}
                  onClick={() =>
                    handleDownloadDataset({ scope: 'plan', format: 'json', download: planDownloadRef })
                  }
                  disabled={planJsonBusy || !planDownloadRef?.uri}
                  data-busy={planJsonBusy ? 'true' : undefined}
                >
                  {planJsonBusy ? '下载中...' : '下载 JSON'}
                </button>
                <button
                  type="button"
                  className={`${styles.actionButton} ${styles.downloadButton}`}
                  onClick={() =>
                    handleDownloadDataset({ scope: 'plan', format: 'csv', download: planDownloadRef })
                  }
                  disabled={planCsvBusy || !planDownloadRef?.uri}
                  data-busy={planCsvBusy ? 'true' : undefined}
                >
                  {planCsvBusy ? '下载中...' : '下载 CSV'}
                </button>
                <span className={styles.statusLabel}>
                  {isSummaryLoading
                    ? '加载中'
                    : totalCombinations > 0
                      ? `共 ${formatStatNumber(totalCombinations)} 条`
                      : '暂无数据'}
                </span>
                {planDownloadError ? (
                  <span className={styles.chunkError}>{planDownloadError}</span>
                ) : null}
              </div>
            </div>
            <div
              id={plan ? `combination-results-${plan.id}` : 'combination-results'}
              className={`${styles.combinationContent} ${
                isCombinationExpanded ? styles.combinationExpanded : styles.combinationCollapsed
              }`}
            >
              <div className={styles.overviewGrid}>
                {overviewCards.map((card) => (
                  <div key={card.label} className={styles.overviewCard}>
                    <span className={styles.overviewLabel}>{card.label}</span>
                    <span className={styles.overviewValue}>{card.value}</span>
                    {card.hint ? <span className={styles.overviewHint}>{card.hint}</span> : null}
                  </div>
                ))}
              </div>
              <div className={styles.chunkSection}>
                <h4 className={styles.chunkHeading}>Chunk 列表</h4>
                {chunkEntries.length === 0 ? (
                  <p className={styles.placeholder}>暂无 chunk 数据，等待任务执行或刷新。</p>
                ) : (
                  <ul className={styles.chunkList}>
                    {chunkEntries.map((entry) => {
                      const jsonBusy = Boolean(
                        downloadBusyMap[buildDownloadBusyKey('chunk', 'json', entry.index)]
                      );
                      const csvBusy = Boolean(
                        downloadBusyMap[buildDownloadBusyKey('chunk', 'csv', entry.index)]
                      );
                      const errorMessage =
                        downloadErrorMap[buildDownloadScopeKey('chunk', entry.index)] ?? null;
                      const statusTone = resolveChunkStatusTone(entry.status);
                      const rawPercent = entry.percent ?? 0;
                      const normalizedProgress = Number.isFinite(rawPercent)
                        ? Math.min(Math.max(rawPercent, 0), 100)
                        : 0;
                      return (
                        <li key={entry.index} className={styles.chunkItem}>
                          <span
                            className={styles.chunkTimelineMarker}
                            data-status={statusTone}
                            aria-current={entry.status === 'running' ? 'step' : undefined}
                            aria-label={`Chunk ${entry.index} 状态：${formatChunkStatusLabel(entry.status)}`}
                          />
                          <div className={styles.chunkContent}>
                            <div className={styles.chunkHeader}>
                              <span className={styles.chunkIndex}>Chunk {entry.index}</span>
                              <span
                                className={styles.chunkStatusBadge}
                                data-status={statusTone}
                                role="status"
                                aria-live="polite"
                              >
                                {formatChunkStatusLabel(entry.status)}
                              </span>
                            </div>
                            <div
                              className={styles.chunkProgressBar}
                              role="progressbar"
                              aria-valuenow={Number.isFinite(rawPercent) ? Math.round(normalizedProgress) : 0}
                              aria-valuemin={0}
                              aria-valuemax={100}
                              aria-label={`Chunk ${entry.index} 进度`}
                              data-status={statusTone}
                            >
                              <span
                                className={styles.chunkProgressFill}
                                style={{
                                  width: `${normalizedProgress}%`
                                }}
                                aria-hidden
                              />
                            </div>
                            <div className={styles.chunkMeta}>
                              <span>进度：{formatChunkPercent(entry.percent)}</span>
                              <span>样本：{formatStatNumber(entry.samples ?? null)}</span>
                              <span>更新时间：{formatTimestamp(entry.updatedAt)}</span>
                            </div>
                            <div className={styles.chunkActions}>
                              <button
                                type="button"
                                className={`${styles.actionButton} ${styles.downloadButton}`}
                                onClick={() =>
                                  handleDownloadDataset({
                                    scope: 'chunk',
                                    format: 'json',
                                    download: entry.download,
                                    chunkIndex: entry.index
                                  })
                                }
                                disabled={jsonBusy || !entry.download?.uri}
                                data-busy={jsonBusy ? 'true' : undefined}
                              >
                                {jsonBusy ? '下载中...' : '下载 JSON'}
                              </button>
                              <button
                                type="button"
                                className={`${styles.actionButton} ${styles.downloadButton}`}
                                onClick={() =>
                                  handleDownloadDataset({
                                    scope: 'chunk',
                                    format: 'csv',
                                    download: entry.download,
                                    chunkIndex: entry.index
                                  })
                                }
                                disabled={csvBusy || !entry.download?.uri}
                                data-busy={csvBusy ? 'true' : undefined}
                              >
                                {csvBusy ? '下载中...' : '下载 CSV'}
                              </button>
                              {errorMessage ? <span className={styles.chunkError}>{errorMessage}</span> : null}
                            </div>
                          </div>
                        </li>
                      );
                    })}
                  </ul>
                )}
              </div>
              <div className={styles.tableWrapper}>
                {isSummaryFailed ? (
                  <div className={styles.errorBox} role="alert">
                    <p className={styles.errorMessage}>加载组合结果失败：{tableError}</p>
                    <button
                      type="button"
                      className={styles.errorAction}
                      onClick={handleRefreshCombinationData}
                      disabled={isSummaryLoading}
                    >
                      重试
                    </button>
                  </div>
                ) : !hasRequestedCombinations && !hasCombinationAggregates ? (
                  <p className={styles.placeholder}>展开后将加载最近的组合结果。</p>
                ) : isSummaryLoading && !hasCombinationAggregates ? (
                  <div className={styles.placeholderStack}>
                    <p className={styles.placeholder}>组合结果加载中...</p>
                  </div>
                ) : !hasCombinationAggregates ? (
                  <p className={styles.placeholder}>当前暂无组合评估结果。</p>
                ) : (
                  <>
                    <table className={styles.combinationTable}>
                      <thead>
                        <tr>
                          <th rowSpan={horizonKeys.length > 0 ? 2 : 1} className={styles.headerCell}>
                            组合
                          </th>
                          <th rowSpan={horizonKeys.length > 0 ? 2 : 1} className={styles.headerCell}>
                            任务
                          </th>
                          {metricFields.map((field) => {
                            const label = formatFieldLabel(field);
                            return (
                              <th key={`metric-${field}`} rowSpan={horizonKeys.length > 0 ? 2 : 1} className={styles.headerCell}>
                                <button
                                  type="button"
                                  className={styles.sortableHeader}
                                  onClick={() => handleSort({ type: 'metric', field })}
                                  aria-label={`总体 ${label}排序`}
                                >
                                  {label}
                                  {renderSortIndicator({ type: 'metric', field })}
                                </button>
                              </th>
                            );
                          })}
                          {summaryFields.map((field) => {
                            const label = formatFieldLabel(field);
                            return (
                              <th key={`summary-${field}`} rowSpan={horizonKeys.length > 0 ? 2 : 1} className={styles.headerCell}>
                                <button
                                  type="button"
                                  className={styles.sortableHeader}
                                  onClick={() => handleSort({ type: 'summary', field })}
                                  aria-label={`汇总 ${label}排序`}
                                >
                                  {label}
                                  {renderSortIndicator({ type: 'summary', field })}
                                </button>
                              </th>
                            );
                          })}
                          {horizonKeys.map((horizon) => {
                            const fields = horizonFieldMap[horizon] ?? [];
                            return fields.length > 0 ? (
                              <th
                                key={`group-${horizon}`}
                                className={styles.horizonGroupHeader}
                                colSpan={fields.length}
                              >
                                {horizon}
                              </th>
                            ) : null;
                          })}
                        </tr>
                        {horizonKeys.length > 0 ? (
                          <tr>
                            {horizonKeys.flatMap((horizon) => {
                              const fields = horizonFieldMap[horizon] ?? [];
                              return fields.map((field) => {
                                const label = formatFieldLabel(field);
                                return (
                                  <th key={`${horizon}-${field}`} className={styles.headerCell}>
                                    <button
                                      type="button"
                                      className={`${styles.sortableHeader} ${styles.horizonHeaderButton}`}
                                      onClick={() => handleSort({ type: 'horizon', horizon, field })}
                                      aria-label={`${horizon} ${label}排序`}
                                    >
                                      {label}
                                      {renderSortIndicator({ type: 'horizon', horizon, field })}
                                    </button>
                                  </th>
                                );
                              });
                            })}
                          </tr>
                        ) : null}
                      </thead>
                      <tbody>
                        <Suspense
                          fallback={
                            <tr className={styles.tableSkeletonRow}>
                              <td className={styles.dataCell} colSpan={Math.max(tableColumnCount, 3)}>
                                <div className={styles.tableSkeleton}>
                                  <span className={styles.tableSkeletonBar} />
                                  <span className={styles.tableSkeletonBar} />
                                  <span className={styles.tableSkeletonBar} />
                                </div>
                              </td>
                            </tr>
                          }
                        >
                          <CombinationTableRows
                            entries={displayCombinationEntries}
                            metricFields={metricFields}
                            summaryFields={summaryFields}
                            horizonKeys={horizonKeys}
                            horizonFieldMap={horizonFieldMap}
                            formatValue={formatCombinationValue}
                          />
                        </Suspense>
                      </tbody>
                    </table>
                    {totalPages > 1 ? (
                      <div className={styles.pagination}>
                        <span className={styles.paginationInfo}>
                          第 {pageStartItem} - {pageEndItem} 条 / 共 {formatStatNumber(totalCombinations)} 条
                        </span>
                        <div className={styles.paginationControls}>
                          <button
                            type="button"
                            className={styles.actionButton}
                            onClick={() => handlePageChange(displayPage - 1)}
                            disabled={!canGoPrevious || isSummaryLoading}
                          >
                            上一页
                          </button>
                          <span className={styles.paginationStatus}>
                            第 {safeDisplayPage} / {totalPages} 页
                          </span>
                          <button
                            type="button"
                            className={styles.actionButton}
                            onClick={() => handlePageChange(displayPage + 1)}
                            disabled={!canGoNext || isSummaryLoading}
                          >
                            下一页
                          </button>
                        </div>
                      </div>
                    ) : null}
                  </>
                )}
              </div>
            </div>
          </section>
        </div>
      )}
    </div>
  );
}

export default OptimizerPlanDetail;
