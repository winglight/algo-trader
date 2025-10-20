import { useEffect, useMemo, useState } from 'react';
import type {
  OptimizerPlan,
  OptimizerPlanCombinationAggregate,
  OptimizerPlanCombinationAggregateEntry,
  OptimizerPlanCombinationFieldValue,
  OptimizerPlanReport
} from './types';
import type { OptimizerCombinationResult, OptimizerMetricSet } from '@features/optimizer/types';
import type { RequestStatus } from '@store/slices/optimizerSlice';
import { downloadCombinationsAsCsv, downloadCombinationsAsJson } from '@features/optimizer/utils/export';
import { useAppSelector } from '@store/hooks';
import { usePlanRangeStats } from './usePlanRangeStats';
import styles from './OptimizerPlanDetail.module.css';

interface OptimizerPlanDetailProps {
  plan: OptimizerPlan | null;
  reports: OptimizerPlanReport[];
  reportsStatus: RequestStatus;
  runStatus: RequestStatus;
  stopTaskStatus?: RequestStatus;
  combinationAggregates: OptimizerPlanCombinationAggregate | null;
  combinationAggregatesStatus: RequestStatus;
  combinationAggregatesError?: string;
  onRefreshReports?: () => void;
  onRefreshCombinationAggregates?: () => void;
  onViewReports?: () => void;
  onStart?: () => void;
  onStop?: () => void;
  onRun?: () => void;
  onStopTask?: (taskId: string) => void;
  onDelete?: () => void;
  onEdit?: () => void;
}

const PAGE_SIZE = 10;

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

const formatParameterValue = (value: unknown): string => {
  if (value === null || value === undefined) {
    return '—';
  }
  if (typeof value === 'number') {
    return Number.isFinite(value) ? value.toString() : '—';
  }
  if (typeof value === 'boolean') {
    return value ? 'true' : 'false';
  }
  if (Array.isArray(value)) {
    return value.map((item) => formatParameterValue(item)).join(', ');
  }
  if (typeof value === 'object') {
    try {
      return JSON.stringify(value);
    } catch (error) {
      return String(value);
    }
  }
  return String(value);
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
  sharperatio: '夏普比率',
  totalreturn: '总收益率',
  maxdrawdown: '最大回撤',
  hitrate: '命中率',
  bestsharpe: '最佳夏普',
  bestmaxdrawdown: '最佳回撤',
  successfulcombinations: '成功组合数',
  testedcombinations: '评估组合数',
  bestscore: '最佳评分',
  taskbestscore: '任务最佳评分',
  averagereturn: '平均收益',
  horizonaveragereturn: '平均收益',
  horizontotalreturn: '总收益率',
  horizonhitrate: '命中率',
  horizonsharperatio: '夏普比率',
  horizonmaxdrawdown: '最大回撤',
  horizonscore: '评分',
  objective: '目标值',
  completedat: '完成时间'
};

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

const toExportableCombination = (
  entry: OptimizerPlanCombinationAggregateEntry
): OptimizerCombinationResult => {
  const horizons: Record<string, OptimizerMetricSet> = {};
  for (const [horizon, metrics] of Object.entries(entry.horizons)) {
    horizons[horizon] = buildMetricSet(metrics);
  }
  const baseMetrics = buildMetricSet(entry.metrics);
  return {
    index: entry.combinationIndex ?? 0,
    feature: entry.feature,
    parameters: entry.parameters,
    metrics: {
      ...baseMetrics,
      horizons
    }
  };
};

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

function OptimizerPlanDetail({
  plan,
  reports,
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
  const combinationEntries = combinationAggregates?.entries ?? [];
  const metricFields = combinationAggregates?.metrics ?? [];
  const summaryFields = combinationAggregates?.summaryFields ?? [];
  const horizonFieldMap = combinationAggregates?.horizonFields ?? {};
  const horizonKeys = useMemo(() => {
    return Object.keys(horizonFieldMap)
      .filter((key) => Array.isArray(horizonFieldMap[key]) && horizonFieldMap[key].length > 0)
      .sort((a, b) => a.localeCompare(b, 'en', { numeric: true, sensitivity: 'base' }));
  }, [horizonFieldMap]);
  const baseParameters = plan ? formatBaseParameters(plan.parameters.base) : [];
  const featureParameters = plan ? formatFeatureParameters(plan.parameters.features) : [];
  const isActive = plan?.isActive === true;
  const [isMetricsExpanded, setIsMetricsExpanded] = useState(false);
  const [currentPage, setCurrentPage] = useState(1);
  const [sortState, setSortState] = useState<CombinationSortState | null>(null);
  const [isParametersExpanded, setIsParametersExpanded] = useState(false);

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

  useEffect(() => {
    setIsMetricsExpanded(false);
    setIsParametersExpanded(false);
  }, [plan?.id]);

  useEffect(() => {
    setCurrentPage(1);
    setSortState(null);
  }, [plan?.id]);

  const combinationRefreshKey = useMemo(
    () =>
      combinationEntries
        .map((item) => `${item.taskId}:${item.combinationIndex ?? ''}:${item.completedAt ?? ''}`)
        .join('|'),
    [combinationEntries]
  );

  useEffect(() => {
    setCurrentPage(1);
  }, [combinationRefreshKey]);

  const handleToggleMetrics = () => {
    setIsMetricsExpanded((previous) => !previous);
  };

  const handleToggleParameters = () => {
    setIsParametersExpanded((previous) => !previous);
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

  const exportableCombinations = useMemo<OptimizerCombinationResult[]>(() => {
    return combinationEntries.map((entry) => toExportableCombination(entry));
  }, [combinationEntries]);

  const hasCombinationAggregates = combinationEntries.length > 0;
  const isSummaryLoading = combinationAggregatesStatus === 'loading';
  const isSummaryFailed = combinationAggregatesStatus === 'failed';

  const handleExportJson = () => {
    if (!plan || !hasCombinationAggregates) {
      return;
    }
    downloadCombinationsAsJson(exportableCombinations, `${plan.id}-combinations.json`);
  };

  const handleExportCsv = () => {
    if (!plan || !hasCombinationAggregates) {
      return;
    }
    downloadCombinationsAsCsv(exportableCombinations, `${plan.id}-combinations.csv`);
  };

  const handleSort = (candidate: CombinationSortCandidate) => {
    setCurrentPage(1);
    setSortState((previous) => {
      if (
        previous &&
        previous.type === candidate.type &&
        (candidate.type === 'horizon'
          ? previous.type === 'horizon' &&
            previous.horizon === candidate.horizon &&
            previous.field === candidate.field
          : previous.type !== 'horizon' && previous.field === candidate.field)
      ) {
        return { ...previous, direction: previous.direction === 'asc' ? 'desc' : 'asc' };
      }
      return { ...candidate, direction: 'desc' };
    });
  };

  const sortedCombinations = useMemo(() => {
    if (!sortState) {
      return combinationEntries;
    }
    const sorted = [...combinationEntries];
    sorted.sort((a, b) => {
      const resolveValue = (entry: OptimizerPlanCombinationAggregateEntry): number | null => {
        if (sortState.type === 'metric') {
          if (sortState.field === 'score' && typeof entry.score === 'number') {
            return entry.score;
          }
          return toNumericValue(entry.metrics[sortState.field] ?? null);
        }
        if (sortState.type === 'summary') {
          return toNumericValue(entry.summary[sortState.field] ?? null);
        }
        const horizonMetrics = entry.horizons[sortState.horizon] ?? {};
        return toNumericValue(horizonMetrics[sortState.field] ?? null);
      };
      const aValue = resolveValue(a);
      const bValue = resolveValue(b);
      if (aValue === null && bValue === null) {
        return 0;
      }
      if (aValue === null) {
        return 1;
      }
      if (bValue === null) {
        return -1;
      }
      return sortState.direction === 'asc' ? aValue - bValue : bValue - aValue;
    });
    return sorted;
  }, [combinationEntries, sortState]);

  const totalPages = sortedCombinations.length > 0 ? Math.ceil(sortedCombinations.length / PAGE_SIZE) : 0;
  const pageStartIndex = (currentPage - 1) * PAGE_SIZE;
  const pageEndIndex = pageStartIndex + PAGE_SIZE;
  const paginatedCombinations = sortedCombinations.slice(pageStartIndex, pageEndIndex);
  const pageStartItem = pageStartIndex + 1;
  const pageEndItem = Math.min(pageEndIndex, sortedCombinations.length);
  const canGoPrevious = currentPage > 1;
  const canGoNext = totalPages > 0 && currentPage < totalPages;

  useEffect(() => {
    if (sortedCombinations.length === 0) {
      setCurrentPage(1);
      return;
    }
    if (totalPages > 0 && currentPage > totalPages) {
      setCurrentPage(totalPages);
    }
  }, [sortedCombinations, totalPages, currentPage]);

  const isActiveSort = (candidate: CombinationSortCandidate) => {
    if (!sortState) {
      return false;
    }
    if (candidate.type !== sortState.type) {
      return false;
    }
    if (candidate.type === 'horizon' && sortState.type === 'horizon') {
      return candidate.horizon === sortState.horizon && candidate.field === sortState.field;
    }
    if (candidate.type !== 'horizon' && sortState.type !== 'horizon') {
      return candidate.field === sortState.field;
    }
    return false;
  };

  const renderSortIndicator = (candidate: CombinationSortCandidate) => {
    if (!isActiveSort(candidate) || !sortState) {
      return <span className={styles.sortIndicator} aria-hidden>↕</span>;
    }
    return (
      <span className={styles.sortIndicator} aria-hidden>
        {sortState.direction === 'asc' ? '↑' : '↓'}
      </span>
    );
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
              <h3 className={styles.sectionTitle}>组合结果</h3>
              <div className={styles.sectionActions}>
                <button
                  type="button"
                  className={styles.actionButton}
                  onClick={() => onRefreshCombinationAggregates?.()}
                  disabled={isSummaryLoading || !onRefreshCombinationAggregates}
                >
                  刷新
                </button>
                <button
                  type="button"
                  className={styles.actionButton}
                  onClick={handleExportJson}
                  disabled={!hasCombinationAggregates}
                >
                  导出 JSON
                </button>
                <button
                  type="button"
                  className={styles.actionButton}
                  onClick={handleExportCsv}
                  disabled={!hasCombinationAggregates}
                >
                  导出 CSV
                </button>
              </div>
            </div>
            {isSummaryFailed ? (
              <div className={styles.errorBox} role="alert">
                <p className={styles.errorMessage}>
                  加载组合结果失败：{combinationAggregatesError ?? '请稍后重试。'}
                </p>
                {onRefreshCombinationAggregates ? (
                  <button
                    type="button"
                    className={styles.errorAction}
                    onClick={() => onRefreshCombinationAggregates()}
                    disabled={isSummaryLoading}
                  >
                    重试
                  </button>
                ) : null}
              </div>
            ) : isSummaryLoading && !hasCombinationAggregates ? (
              <p className={styles.placeholder}>组合结果加载中...</p>
            ) : !hasCombinationAggregates ? (
              <p className={styles.placeholder}>当前暂无组合评估结果。</p>
            ) : (
              <div className={styles.tableWrapper}>
                <table className={styles.combinationTable}>
                  <thead>
                    <tr>
                      <th
                        rowSpan={horizonKeys.length > 0 ? 2 : 1}
                        className={`${styles.headerCell} ${styles.indexColumn}`}
                      >
                        组合
                      </th>
                      <th
                        rowSpan={horizonKeys.length > 0 ? 2 : 1}
                        className={`${styles.headerCell} ${styles.taskColumn}`}
                      >
                        任务
                      </th>
                      <th
                        rowSpan={horizonKeys.length > 0 ? 2 : 1}
                        className={`${styles.headerCell} ${styles.timestampColumn}`}
                      >
                        完成时间
                      </th>
                      <th
                        rowSpan={horizonKeys.length > 0 ? 2 : 1}
                        className={`${styles.headerCell} ${styles.featureColumn}`}
                      >
                        特征
                      </th>
                      {metricFields.map((field) => {
                        const className = `${styles.headerCell} ${
                          field === 'score' ? styles.scoreColumn : ''
                        }`;
                        const label = formatFieldLabel(field);
                        return (
                          <th key={`metric-${field}`} rowSpan={horizonKeys.length > 0 ? 2 : 1} className={className}>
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
                      <th
                        rowSpan={horizonKeys.length > 0 ? 2 : 1}
                        className={`${styles.headerCell} ${styles.parametersColumn}`}
                      >
                        参数
                      </th>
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
                    {paginatedCombinations.map((combo) => (
                      <tr
                        key={`${combo.taskId}-${combo.combinationIndex ?? 'n/a'}-${combo.completedAt ?? 'pending'}`}
                      >
                        <td className={`${styles.dataCell} ${styles.indexColumn}`}>
                          {combo.combinationIndex ?? '—'}
                        </td>
                        <td className={`${styles.dataCell} ${styles.taskColumn}`}>{combo.taskId}</td>
                        <td className={`${styles.dataCell} ${styles.timestampColumn}`}>
                          {formatTimestamp(combo.completedAt)}
                        </td>
                        <td className={`${styles.dataCell} ${styles.featureColumn}`}>
                          {combo.feature ?? '基础'}
                        </td>
                        {metricFields.map((field) => {
                          const value =
                            field === 'score' && typeof combo.score === 'number'
                              ? combo.score
                              : combo.metrics[field] ?? null;
                          return (
                            <td
                              key={`${combo.taskId}-${combo.combinationIndex ?? 'n/a'}-metric-${field}`}
                              className={`${styles.dataCell} ${styles.numericCell}`}
                            >
                              {formatCombinationValue(value ?? null)}
                            </td>
                          );
                        })}
                        {summaryFields.map((field) => (
                          <td
                            key={`${combo.taskId}-${combo.combinationIndex ?? 'n/a'}-summary-${field}`}
                            className={`${styles.dataCell} ${styles.numericCell}`}
                          >
                            {formatCombinationValue(combo.summary[field] ?? null)}
                          </td>
                        ))}
                        {horizonKeys.flatMap((horizon) => {
                          const fields = horizonFieldMap[horizon] ?? [];
                          const metrics = combo.horizons[horizon] ?? {};
                          return fields.map((field) => (
                            <td
                              key={`${combo.taskId}-${combo.combinationIndex ?? 'n/a'}-${horizon}-${field}`}
                              className={`${styles.dataCell} ${styles.numericCell}`}
                            >
                              {formatCombinationValue(metrics[field] ?? null)}
                            </td>
                          ));
                        })}
                        <td className={`${styles.dataCell} ${styles.parametersColumn}`}>
                          {Object.keys(combo.parameters).length === 0 ? (
                            <span className={styles.parameterPlaceholder}>—</span>
                          ) : (
                            <div className={styles.parameterList}>
                              {Object.entries(combo.parameters).map(([key, value]) => (
                                <div key={key} className={styles.parameterItem}>
                                  <span className={styles.paramKey}>{key}</span>
                                  <span className={styles.paramValue}>{formatParameterValue(value)}</span>
                                </div>
                              ))}
                            </div>
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
                {sortedCombinations.length > PAGE_SIZE ? (
                  <div className={styles.pagination}>
                    <span className={styles.paginationInfo}>
                      第 {pageStartItem} - {pageEndItem} 条 / 共 {sortedCombinations.length} 条
                    </span>
                    <div className={styles.paginationControls}>
                      <button
                        type="button"
                        className={styles.actionButton}
                        onClick={() => setCurrentPage((page) => Math.max(1, page - 1))}
                        disabled={!canGoPrevious}
                      >
                        上一页
                      </button>
                      <span className={styles.paginationStatus}>
                        第 {currentPage} / {totalPages} 页
                      </span>
                      <button
                        type="button"
                        className={styles.actionButton}
                        onClick={() => setCurrentPage((page) => Math.min(totalPages, page + 1))}
                        disabled={!canGoNext}
                      >
                        下一页
                      </button>
                    </div>
                  </div>
                ) : null}
              </div>
            )}
          </section>
        </div>
      )}
    </div>
  );
}

export default OptimizerPlanDetail;
