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

const renderHorizonSummary = (horizons: Record<string, OptimizerMetricSet>) => {
  const entries = Object.entries(horizons);
  if (entries.length === 0) {
    return <span className={styles.muted}>—</span>;
  }
  return (
    <ul className={styles.horizonList}>
      {entries.map(([horizon, metrics]) => (
        <li key={horizon}>
          <span className={styles.horizonLabel}>{horizon}</span>
          <span className={styles.horizonValues}>
            夏普 {metrics.sharpeRatio.toFixed(4)} · 回撤 {metrics.maxDrawdown.toFixed(4)} · 收益 {metrics.totalReturn.toFixed(4)}
          </span>
        </li>
      ))}
    </ul>
  );
};

type CombinationSortKey = 'sharpeRatio' | 'maxDrawdown' | 'totalReturn';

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
  const token = useAppSelector((state) => state.auth?.token ?? null);
  const latestReport = reports[0] ?? null;
  const combinations = useMemo(() => latestReport?.combinations ?? [], [latestReport]);
  const baseParameters = plan ? formatBaseParameters(plan.parameters.base) : [];
  const featureParameters = plan ? formatFeatureParameters(plan.parameters.features) : [];
  const isActive = plan?.isActive === true;
  const [isMetricsExpanded, setIsMetricsExpanded] = useState(false);
  const [currentPage, setCurrentPage] = useState(1);
  const [sortConfig, setSortConfig] = useState<{ key: CombinationSortKey; direction: 'asc' | 'desc' } | null>(null);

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
  }, [plan?.id]);

  useEffect(() => {
    setCurrentPage(1);
    setSortConfig(null);
  }, [plan?.id]);

  const latestReportId = latestReport?.taskId ?? null;

  useEffect(() => {
    setCurrentPage(1);
  }, [latestReportId]);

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

  const handleSort = (key: CombinationSortKey) => {
    setCurrentPage(1);
    setSortConfig((previous) => {
      if (previous?.key === key) {
        return { key, direction: previous.direction === 'asc' ? 'desc' : 'asc' };
      }
      return { key, direction: 'desc' };
    });
  };

  const sortedCombinations = useMemo(() => {
    if (!sortConfig) {
      return combinations;
    }
    const sorted = [...combinations];
    sorted.sort((a, b) => {
      const aValue = a.metrics[sortConfig.key];
      const bValue = b.metrics[sortConfig.key];
      if (aValue === bValue) {
        return 0;
      }
      return sortConfig.direction === 'asc' ? aValue - bValue : bValue - aValue;
    });
    return sorted;
  }, [combinations, sortConfig]);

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

  const renderSortIndicator = (key: CombinationSortKey) => {
    if (sortConfig?.key !== key) {
      return <span className={styles.sortIndicator} aria-hidden>↕</span>;
    }
    return (
      <span className={styles.sortIndicator} aria-hidden>
        {sortConfig.direction === 'asc' ? '↑' : '↓'}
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
                  <thead>
                    <tr>
                      <th>序号</th>
                      <th>特征</th>
                      <th>
                        <button
                          type="button"
                          className={styles.sortableHeader}
                          onClick={() => handleSort('sharpeRatio')}
                        >
                          夏普比率
                          {renderSortIndicator('sharpeRatio')}
                        </button>
                      </th>
                      <th>
                        <button
                          type="button"
                          className={styles.sortableHeader}
                          onClick={() => handleSort('maxDrawdown')}
                        >
                          最大回撤
                          {renderSortIndicator('maxDrawdown')}
                        </button>
                      </th>
                      <th>
                        <button
                          type="button"
                          className={styles.sortableHeader}
                          onClick={() => handleSort('totalReturn')}
                        >
                          总收益率
                          {renderSortIndicator('totalReturn')}
                        </button>
                      </th>
                      <th>评分</th>
                      <th>分时段指标</th>
                    </tr>
                  </thead>
                  <tbody>
                    {paginatedCombinations.map((combo) => (
                      <tr key={combo.index}>
                        <td>{combo.index}</td>
                        <td>{combo.feature ?? 'base'}</td>
                        <td>{combo.metrics.sharpeRatio.toFixed(4)}</td>
                        <td>{combo.metrics.maxDrawdown.toFixed(4)}</td>
                        <td>{combo.metrics.totalReturn.toFixed(4)}</td>
                        <td>{combo.metrics.score.toFixed(4)}</td>
                        <td>{renderHorizonSummary(combo.metrics.horizons)}</td>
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
