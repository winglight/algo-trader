import { useEffect, useMemo, useState } from 'react';
import type { OptimizerPlan, OptimizerPlanReport } from './types';
import type { OptimizerMetricSet } from '@features/optimizer/types';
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
  onRefreshReports?: () => void;
  onViewReports?: () => void;
  onStart?: () => void;
  onStop?: () => void;
  onRun?: () => void;
  onStopTask?: (taskId: string) => void;
  onDelete?: () => void;
  onEdit?: () => void;
}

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

const METRIC_LABELS: Record<keyof Pick<OptimizerMetricSet, 'sharpeRatio' | 'maxDrawdown' | 'totalReturn'>, string> = {
  sharpeRatio: '夏普',
  maxDrawdown: '回撤',
  totalReturn: '收益'
};

type SortDirection = 'asc' | 'desc';

type SortState =
  | {
      type: 'overall';
      metric: keyof Pick<OptimizerMetricSet, 'sharpeRatio' | 'maxDrawdown' | 'totalReturn'>;
      direction: SortDirection;
    }
  | {
      type: 'horizon';
      horizon: string;
      metric: keyof Pick<OptimizerMetricSet, 'sharpeRatio' | 'maxDrawdown' | 'totalReturn'>;
      direction: SortDirection;
    };

const METRIC_KEYS: Array<keyof Pick<OptimizerMetricSet, 'sharpeRatio' | 'maxDrawdown' | 'totalReturn'>> = [
  'sharpeRatio',
  'maxDrawdown',
  'totalReturn'
];

const formatMetricValue = (value: number | null | undefined) => {
  if (value == null || Number.isNaN(value) || !Number.isFinite(value)) {
    return '--';
  }
  return value.toFixed(4);
};

function OptimizerPlanDetail({
  plan,
  reports,
  reportsStatus,
  runStatus,
  stopTaskStatus = 'idle',
  onRefreshReports,
  onViewReports,
  onStart,
  onStop,
  onRun,
  onStopTask,
  onDelete,
  onEdit
}: OptimizerPlanDetailProps) {
  let token: string | null;
  try {
    token = useAppSelector((state) => state.auth.token);
  } catch (selectorError) {
    token = null;
  }
  const latestReport = reports[0] ?? null;
  const combinations = latestReport?.combinations ?? [];
  const baseParameters = plan ? formatBaseParameters(plan.parameters.base) : [];
  const featureParameters = plan ? formatFeatureParameters(plan.parameters.features) : [];
  const isActive = plan?.isActive === true;
  const [isMetricsExpanded, setIsMetricsExpanded] = useState(false);
  const [sortState, setSortState] = useState<SortState | null>(null);

  const horizonKeys = useMemo(() => {
    const keys = new Set<string>();
    for (const combo of combinations) {
      for (const horizon of Object.keys(combo.metrics.horizons ?? {})) {
        keys.add(horizon);
      }
    }
    return Array.from(keys).sort((a, b) => a.localeCompare(b, 'zh-Hans-CN'));
  }, [combinations]);

  const sortedCombinations = useMemo(() => {
    if (!sortState) {
      return combinations;
    }
    const next = [...combinations];
    const getMetricValue = (combo: (typeof combinations)[number]) => {
      if (sortState.type === 'overall') {
        return combo.metrics[sortState.metric];
      }
      const metric = combo.metrics.horizons?.[sortState.horizon]?.[sortState.metric];
      return metric;
    };
    const directionFactor = sortState.direction === 'asc' ? 1 : -1;
    next.sort((a, b) => {
      const valueA = getMetricValue(a);
      const valueB = getMetricValue(b);
      const normalizedA =
        valueA == null || Number.isNaN(valueA) || !Number.isFinite(valueA)
          ? sortState.direction === 'asc'
            ? Number.POSITIVE_INFINITY
            : Number.NEGATIVE_INFINITY
          : valueA;
      const normalizedB =
        valueB == null || Number.isNaN(valueB) || !Number.isFinite(valueB)
          ? sortState.direction === 'asc'
            ? Number.POSITIVE_INFINITY
            : Number.NEGATIVE_INFINITY
          : valueB;
      if (normalizedA === normalizedB) {
        return a.index - b.index;
      }
      return (normalizedA - normalizedB) * directionFactor;
    });
    return next;
  }, [combinations, sortState]);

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
    setSortState(null);
  }, [plan?.id]);

  const handleToggleMetrics = () => {
    setIsMetricsExpanded((previous) => !previous);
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

  const handleExportJson = () => {
    if (!plan || combinations.length === 0) {
      return;
    }
    downloadCombinationsAsJson(combinations, `${plan.id}-combinations.json`);
  };

  const handleExportCsv = () => {
    if (!plan || combinations.length === 0) {
      return;
    }
    downloadCombinationsAsCsv(combinations, `${plan.id}-combinations.csv`);
  };

  const toggleSort = (state: SortState) => {
    setSortState((previous) => {
      if (!previous) {
        return state;
      }
      if (previous.type !== state.type || previous.metric !== state.metric) {
        return state;
      }
      if (previous.type === 'horizon') {
        if (state.type !== 'horizon' || previous.horizon !== state.horizon) {
          return state;
        }
      }

      const nextDirection: SortDirection = previous.direction === 'desc' ? 'asc' : 'desc';
      return { ...previous, direction: nextDirection };
    });
  };

  const resolveSortState = (state: SortState) => {
    const isActive = Boolean(
      sortState &&
        sortState.type === state.type &&
        sortState.metric === state.metric &&
        (sortState.type !== 'horizon' || (state.type === 'horizon' && sortState.horizon === state.horizon))
    );
    return {
      isActive,
      direction: isActive ? sortState?.direction ?? 'desc' : state.direction
    } as const;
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
            <h3 className={styles.sectionTitle}>参数</h3>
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
                        <ul className={styles.parameters}>
                          {feature.entries.map(([key, value]) => (
                            <li key={`${feature.metric}-${key}`}>
                              <span className={styles.paramKey}>{key}</span>
                              <span className={styles.paramValue}>{value}</span>
                            </li>
                          ))}
                        </ul>
                      </div>
                    ))}
                  </div>
                )}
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
                <button type="button" className={styles.actionButton} onClick={handleExportJson} disabled={combinations.length === 0}>
                  导出 JSON
                </button>
                <button type="button" className={styles.actionButton} onClick={handleExportCsv} disabled={combinations.length === 0}>
                  导出 CSV
                </button>
              </div>
            </div>
            {combinations.length === 0 ? (
              <p className={styles.placeholder}>当前暂无组合评估结果。</p>
            ) : (
              <div className={styles.tableWrapper}>
                <table className={styles.combinationTable}>
                  <thead className={styles.combinationHead}>
                    <tr>
                      <th rowSpan={2} className={styles.fixedColumn} scope="col">
                        序号
                      </th>
                      <th rowSpan={2} className={styles.fixedColumn} scope="col">
                        特征
                      </th>
                      <th colSpan={METRIC_KEYS.length} className={styles.groupHeader} scope="colgroup">
                        总体指标
                      </th>
                      {horizonKeys.map((horizon) => (
                        <th key={horizon} colSpan={METRIC_KEYS.length} className={styles.groupHeader} scope="colgroup">
                          {horizon}
                        </th>
                      ))}
                      <th rowSpan={2} className={`${styles.fixedColumn} ${styles.scoreColumn}`} scope="col">
                        评分
                      </th>
                    </tr>
                    <tr>
                      {METRIC_KEYS.map((metricKey) => {
                        const baseState: SortState = {
                          type: 'overall',
                          metric: metricKey,
                          direction: 'desc'
                        };
                        const { isActive, direction } = resolveSortState(baseState);
                        return (
                          <th key={`overall-${metricKey}`} className={styles.metricHeader} scope="col">
                            <button
                              type="button"
                              className={`${styles.sortButton} ${isActive ? styles.sortButtonActive : ''} ${
                                isActive && direction === 'asc' ? styles.sortAsc : ''
                              } ${isActive && direction === 'desc' ? styles.sortDesc : ''}`}
                              aria-pressed={isActive}
                              aria-label={`按 总体 ${METRIC_LABELS[metricKey]} 排序`}
                              onClick={() => toggleSort(baseState)}
                            >
                              <span>{METRIC_LABELS[metricKey]}</span>
                              <span className={styles.sortIcon} aria-hidden />
                            </button>
                          </th>
                        );
                      })}
                      {horizonKeys.flatMap((horizon) =>
                        METRIC_KEYS.map((metricKey) => {
                          const baseState: SortState = {
                            type: 'horizon',
                            horizon,
                            metric: metricKey,
                            direction: 'desc'
                          };
                          const { isActive, direction } = resolveSortState(baseState);
                          return (
                            <th key={`${horizon}-${metricKey}`} className={styles.metricHeader} scope="col">
                              <button
                                type="button"
                                className={`${styles.sortButton} ${isActive ? styles.sortButtonActive : ''} ${
                                  isActive && direction === 'asc' ? styles.sortAsc : ''
                                } ${isActive && direction === 'desc' ? styles.sortDesc : ''}`}
                                aria-pressed={isActive}
                                aria-label={`按 ${horizon} ${METRIC_LABELS[metricKey]} 排序`}
                                onClick={() => toggleSort(baseState)}
                              >
                                <span>{METRIC_LABELS[metricKey]}</span>
                                <span className={styles.sortIcon} aria-hidden />
                              </button>
                            </th>
                          );
                        })
                      )}
                    </tr>
                  </thead>
                  <tbody>
                    {sortedCombinations.map((combo) => (
                      <tr key={combo.index}>
                        <td className={styles.fixedColumn}>{combo.index}</td>
                        <td className={styles.fixedColumn}>{combo.feature ?? 'base'}</td>
                        {METRIC_KEYS.map((metricKey) => (
                          <td key={`overall-${combo.index}-${metricKey}`} className={styles.numericCell}>
                            {formatMetricValue(combo.metrics[metricKey])}
                          </td>
                        ))}
                        {horizonKeys.flatMap((horizon) => {
                          const horizonMetrics = combo.metrics.horizons?.[horizon];
                          return METRIC_KEYS.map((metricKey) => (
                            <td key={`${combo.index}-${horizon}-${metricKey}`} className={styles.numericCell}>
                              {formatMetricValue(horizonMetrics?.[metricKey])}
                            </td>
                          ));
                        })}
                        <td className={`${styles.numericCell} ${styles.scoreColumn}`}>
                          {formatMetricValue(combo.metrics.score)}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </section>
        </div>
      )}
    </div>
  );
}

export default OptimizerPlanDetail;
