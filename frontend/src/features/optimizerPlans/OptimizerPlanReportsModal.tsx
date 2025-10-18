import { useCallback, useMemo, useState } from 'react';
import Modal from '@components/modals/Modal';
import { downloadCombinationsAsCsv, downloadCombinationsAsJson } from '@features/optimizer/utils/export';
import type { OptimizerCombinationResult, OptimizerMetricSet } from '@features/optimizer/types';
import type { OptimizerPlan, OptimizerPlanReport } from './types';
import type { RequestStatus } from '@store/slices/optimizerSlice';
import { useAppSelector } from '@store/hooks';
import { generateOptimizerStrategy, stopOptimizerTask } from '@services/optimizerApi';
import styles from './OptimizerPlanReportsModal.module.css';

interface OptimizerPlanReportsModalProps {
  open: boolean;
  onClose: () => void;
  plan: OptimizerPlan;
  reports: OptimizerPlanReport[];
  reportsStatus: RequestStatus;
  onRefresh: () => Promise<unknown> | unknown;
}

interface RuntimeSummary {
  status: string;
  expectedDurationSeconds: number | null;
  actualDurationSeconds: number | null;
  testsPerSecond: number | null;
  estimatedTotalCombinations: number | null;
  actualTotalCombinations: number | null;
}

interface DistributionConfig {
  title: string;
  histogramKey: string;
  distributionKey: string;
  valueFormatter: (value: number | null) => string;
  bucketFormatter: (value: number | null) => string;
  meanLabel: string;
  labels: Record<string, string>;
}

interface CombinationPayload {
  base: Record<string, unknown>;
  features: Record<string, Record<string, unknown>>;
}

const isRecord = (value: unknown): value is Record<string, unknown> => {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
};

const toNumber = (value: unknown): number | null => {
  if (typeof value === 'number') {
    return Number.isFinite(value) ? value : null;
  }
  if (typeof value === 'string') {
    const trimmed = value.trim();
    if (!trimmed) {
      return null;
    }
    const normalized = trimmed.endsWith('%') ? trimmed.slice(0, -1) : trimmed;
    const parsed = Number(normalized);
    return Number.isFinite(parsed) ? parsed : null;
  }
  if (typeof value === 'boolean') {
    return value ? 1 : 0;
  }
  return null;
};

const toPositiveNumber = (value: unknown): number | null => {
  const numeric = toNumber(value);
  if (numeric === null) {
    return null;
  }
  return Number.isFinite(numeric) ? numeric : null;
};

const formatTimestamp = (value: string | null | undefined): string => {
  if (!value) {
    return '—';
  }
  const date = new Date(value);
  if (!Number.isFinite(date.getTime())) {
    return value;
  }
  return date.toLocaleString();
};

const formatNumber = (value: unknown, digits = 2): string => {
  const numeric = toNumber(value);
  if (numeric === null) {
    return '—';
  }
  return numeric.toFixed(digits);
};

const formatPercent = (value: unknown, digits = 1): string => {
  const numeric = toNumber(value);
  if (numeric === null) {
    return '—';
  }
  const scaled = Math.abs(numeric) <= 1 ? numeric * 100 : numeric;
  return `${scaled.toFixed(digits)}%`;
};

const formatDrawdown = (value: unknown, digits = 2): string => {
  const numeric = toNumber(value);
  if (numeric === null) {
    return '—';
  }
  const scaled = Math.abs(numeric) <= 1 ? numeric * 100 : numeric;
  return `${scaled.toFixed(digits)}%`;
};

const formatDuration = (value: unknown): string => {
  const numeric = toNumber(value);
  if (numeric === null || numeric < 0 || !Number.isFinite(numeric)) {
    return '—';
  }
  const totalSeconds = Math.round(numeric);
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  const parts: string[] = [];
  if (hours > 0) {
    parts.push(`${hours} 小时`);
  }
  if (minutes > 0) {
    parts.push(`${minutes} 分`);
  }
  if (seconds > 0 || parts.length === 0) {
    parts.push(`${seconds} 秒`);
  }
  return parts.join(' ');
};

const formatCount = (value: unknown): string => {
  const numeric = toNumber(value);
  if (numeric === null) {
    return '—';
  }
  return Math.round(numeric).toLocaleString();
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

const splitCombinationParameters = (
  parameters: Record<string, unknown>
): CombinationPayload => {
  const base: Record<string, unknown> = {};
  const features: Record<string, Record<string, unknown>> = {};
  Object.entries(parameters ?? {}).forEach(([key, value]) => {
    if (key.includes('__')) {
      const [metric, param] = key.split('__');
      if (!features[metric]) {
        features[metric] = {};
      }
      features[metric][param] = value;
    } else {
      base[key] = value;
    }
  });
  return { base, features };
};

const encodePayload = (payload: unknown): string => {
  try {
    return JSON.stringify(payload ?? {}, null, 2);
  } catch (error) {
    console.warn('无法序列化参数', error);
    return '{}';
  }
};

const copyToClipboard = async (text: string): Promise<void> => {
  if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
    await navigator.clipboard.writeText(text);
    return;
  }
  if (typeof document === 'undefined') {
    throw new Error('Clipboard API 不可用');
  }
  const textarea = document.createElement('textarea');
  textarea.value = text;
  textarea.style.position = 'fixed';
  textarea.style.opacity = '0';
  document.body.appendChild(textarea);
  textarea.focus();
  textarea.select();
  try {
    document.execCommand('copy');
  } finally {
    document.body.removeChild(textarea);
  }
};

const pickRuntimeSummary = (report: OptimizerPlanReport): RuntimeSummary | null => {
  const summary = isRecord(report.report?.summary) ? report.report?.summary : null;
  const runtime = isRecord(summary?.runtime)
    ? (summary?.runtime as Record<string, unknown>)
    : isRecord(report.runtime)
      ? report.runtime
      : null;
  if (!runtime) {
    return null;
  }
  const status = typeof runtime.status === 'string' ? runtime.status : report.state;
  return {
    status,
    expectedDurationSeconds: toPositiveNumber(runtime.expected_duration_seconds),
    actualDurationSeconds: toPositiveNumber(runtime.actual_duration_seconds),
    testsPerSecond: toPositiveNumber(runtime.tests_per_second),
    estimatedTotalCombinations: toPositiveNumber(runtime.estimated_total_combinations),
    actualTotalCombinations: toPositiveNumber(runtime.actual_total_combinations)
  };
};

const resolveSummary = (report: OptimizerPlanReport): Record<string, unknown> => {
  if (isRecord(report.report?.summary)) {
    return report.report?.summary as Record<string, unknown>;
  }
  return {};
};

const getFailReasons = (report: OptimizerPlanReport): string[] => {
  const rawReasons = isRecord(report.report)
    ? (report.report.fail_reasons as unknown[] | undefined)
    : undefined;
  if (!rawReasons || rawReasons.length === 0) {
    return [];
  }
  const unique = new Set<string>();
  rawReasons.forEach((item) => {
    if (item === null || item === undefined) {
      return;
    }
    const text = String(item).trim();
    if (!text || unique.has(text)) {
      return;
    }
    unique.add(text);
  });
  return Array.from(unique);
};

const distributionConfigs: DistributionConfig[] = [
  {
    title: '收益率分布',
    histogramKey: 'annual_return_histogram',
    distributionKey: 'annual_return_distribution',
    valueFormatter: (value) => formatPercent(value, 1),
    bucketFormatter: (value) => formatPercent(value, 1),
    meanLabel: '平均收益',
    labels: {
      min: '最小',
      p25: '25分位',
      p50: '中位数',
      p75: '75分位',
      max: '最大'
    }
  },
  {
    title: '回撤率分布',
    histogramKey: 'max_drawdown_histogram',
    distributionKey: 'max_drawdown_distribution',
    valueFormatter: (value) => formatPercent(value, 1),
    bucketFormatter: (value) => formatPercent(value, 1),
    meanLabel: '平均回撤',
    labels: {
      min: '最小',
      p25: '25分位',
      p50: '中位数',
      p75: '75分位',
      max: '最大'
    }
  },
  {
    title: '夏普分布',
    histogramKey: 'sharpe_histogram',
    distributionKey: 'sharpe_distribution',
    valueFormatter: (value) => formatNumber(value, 2),
    bucketFormatter: (value) => formatNumber(value, 2),
    meanLabel: '平均夏普',
    labels: {
      min: '最小',
      p25: '25分位',
      p50: '中位数',
      p75: '75分位',
      max: '最大'
    }
  }
];

const calculateHistogramTicks = (counts: number[]): number[] => {
  if (!counts.length) {
    return [0];
  }
  const max = counts.reduce((acc, value) => (value > acc ? value : acc), 0);
  if (max <= 0) {
    return [0];
  }
  const steps = 4;
  const ticks: number[] = [];
  for (let i = steps; i >= 0; i -= 1) {
    const value = Math.round((max * i) / steps);
    if (!ticks.length || ticks[ticks.length - 1] !== value) {
      ticks.push(value);
    }
  }
  if (ticks[ticks.length - 1] !== 0) {
    ticks.push(0);
  }
  return ticks;
};

const SuccessfulCombinationCard = ({
  combination,
  index,
  taskId,
  onCopy,
  onGenerate,
  busy
}: {
  combination: OptimizerCombinationResult;
  index: number;
  taskId: string;
  onCopy: (payload: CombinationPayload, type: 'base' | 'feature') => Promise<void>;
  onGenerate: (payload: CombinationPayload, options: { defaultName: string; taskId: string }) => Promise<void>;
  busy: boolean;
}) => {
  const { base, features } = splitCombinationParameters(combination.parameters ?? {});
  const baseText = encodePayload(base);
  const featureText = encodePayload(features);
  const metricTags = [
    Number.isFinite(combination.metrics.sharpeRatio)
      ? `Sharpe ${formatNumber(combination.metrics.sharpeRatio, 3)}`
      : null,
    Number.isFinite(combination.metrics.maxDrawdown)
      ? `回撤 ${formatPercent(combination.metrics.maxDrawdown, 2)}`
      : null,
    Number.isFinite(combination.metrics.totalReturn)
      ? `收益 ${formatPercent(combination.metrics.totalReturn, 2)}`
      : null,
    Number.isFinite(combination.metrics.score) ? `评分 ${formatNumber(combination.metrics.score, 3)}` : null
  ].filter(Boolean) as string[];
  const [baseCopied, setBaseCopied] = useState(false);
  const [featureCopied, setFeatureCopied] = useState(false);

  const handleCopyBase = async () => {
    await onCopy({ base, features }, 'base');
    setBaseCopied(true);
    setTimeout(() => setBaseCopied(false), 1200);
  };

  const handleCopyFeatures = async () => {
    await onCopy({ base, features }, 'feature');
    setFeatureCopied(true);
    setTimeout(() => setFeatureCopied(false), 1200);
  };

  const handleGenerate = async () => {
    await onGenerate({ base, features }, { defaultName: `${taskId || 'strategy'}-${index + 1}`, taskId });
  };

  return (
    <div className={styles.comboCard}>
      <div className={styles.comboHeader}>
        <h5>组合 #{index + 1}</h5>
        {metricTags.length ? (
          <div className={styles.tagList}>
            {metricTags.map((tag) => (
              <span key={tag} className={styles.tag}>
                {tag}
              </span>
            ))}
          </div>
        ) : null}
      </div>
      <div className={styles.horizonBlock}>{renderHorizonSummary(combination.metrics.horizons ?? {})}</div>
      <div className={styles.comboParams}>
        <div className={styles.comboParamBlock}>
          <h6>基础参数</h6>
          <pre>{baseText}</pre>
        </div>
        <div className={styles.comboParamBlock}>
          <h6>特征参数</h6>
          <pre>{Object.keys(features).length ? featureText : '{}'}</pre>
        </div>
      </div>
      <div className={styles.comboActions}>
        <button type="button" onClick={handleCopyBase} className={styles.inlineButton}>
          {baseCopied ? '已复制基础参数' : '复制基础参数'}
        </button>
        <button
          type="button"
          onClick={handleCopyFeatures}
          className={styles.inlineButton}
          disabled={!Object.keys(features).length}
        >
          {featureCopied ? '已复制特征参数' : '复制特征参数'}
        </button>
        <button type="button" onClick={handleGenerate} className={styles.inlineButton} disabled={busy}>
          {busy ? '生成中…' : '生成策略'}
        </button>
      </div>
    </div>
  );
};

const ReportCard = ({
  report,
  plan,
  onStopTask,
  stopLoading,
  onCopy,
  onGenerate
}: {
  report: OptimizerPlanReport;
  plan: OptimizerPlan;
  onStopTask: () => Promise<void>;
  stopLoading: boolean;
  onCopy: (payload: CombinationPayload, type: 'base' | 'feature') => Promise<void>;
  onGenerate: (payload: CombinationPayload, options: { defaultName: string; taskId: string }) => Promise<void>;
}) => {
  const summary = resolveSummary(report);
  const hasSummary = Object.keys(summary).length > 0;
  const runtime = pickRuntimeSummary(report);
  const failReasons = getFailReasons(report);
  const combinations = report.combinations ?? [];
  const sortedCombinations = useMemo(() => {
    return [...combinations]
      .sort((left, right) => {
        const leftScore = Number.isFinite(left.metrics.totalReturn)
          ? left.metrics.totalReturn
          : Number.isFinite(left.metrics.sharpeRatio)
            ? left.metrics.sharpeRatio
            : Number.NEGATIVE_INFINITY;
        const rightScore = Number.isFinite(right.metrics.totalReturn)
          ? right.metrics.totalReturn
          : Number.isFinite(right.metrics.sharpeRatio)
            ? right.metrics.sharpeRatio
            : Number.NEGATIVE_INFINITY;
        return (rightScore ?? 0) - (leftScore ?? 0);
      })
      .slice(0, 3);
  }, [combinations]);

  const distributions = useMemo(() => {
    return distributionConfigs
      .map((config) => {
        const histogram = Array.isArray((summary as Record<string, unknown>)[config.histogramKey])
          ? ((summary as Record<string, unknown>)[config.histogramKey] as unknown[])
          : [];
        const distribution = isRecord((summary as Record<string, unknown>)[config.distributionKey])
          ? ((summary as Record<string, unknown>)[config.distributionKey] as Record<string, unknown>)
          : null;
        return { config, histogram, distribution };
      })
      .filter((item) => item.histogram.length || item.distribution);
  }, [summary]);

  const successfulCount = toNumber(summary.successful_combinations);
  const testedCount = toNumber(summary.tested_combinations);
  const bestSharpe = summary.best_sharpe ?? summary.bestSharpe;
  const bestDrawdown = summary.best_max_drawdown ?? summary.bestMaxDrawdown;
  const exportDisabled = combinations.length === 0;

  const handleExportJson = () => {
    if (exportDisabled) {
      return;
    }
    downloadCombinationsAsJson(
      combinations,
      `${plan.id}-${report.taskId}-combinations.json`
    );
  };

  const handleExportCsv = () => {
    if (exportDisabled) {
      return;
    }
    downloadCombinationsAsCsv(
      combinations,
      `${plan.id}-${report.taskId}-combinations.csv`
    );
  };

  const [generatingIndex, setGeneratingIndex] = useState<number | null>(null);

  return (
    <article className={styles.reportCard}>
      <header className={styles.reportHeader}>
        <div>
          <h3>任务 {report.taskId}</h3>
          <p className={styles.subTitle}>
            开始于 {formatTimestamp(report.createdAt)} · 完成于 {formatTimestamp(report.completedAt)}
          </p>
        </div>
        <div className={styles.actionRow}>
          <span className={styles.statusPill} data-status={report.state}>
            {report.state === 'completed'
              ? '完成'
              : report.state === 'failed'
                ? '失败'
                : report.state === 'running'
                  ? '进行中'
                  : report.state === 'stopped'
                    ? '已停止'
                    : report.state === 'pending'
                      ? '排队中'
                      : report.state}
          </span>
          {report.state === 'running' ? (
            <button type="button" className={styles.inlineButton} onClick={onStopTask} disabled={stopLoading}>
              {stopLoading ? '停止中…' : '停止任务'}
            </button>
          ) : null}
        </div>
      </header>

      {hasSummary ? (
        <div className={styles.tagList}>
          <span className={styles.tag}>Sharpe {formatNumber(bestSharpe, 3)}</span>
          <span className={styles.tag}>回撤 {formatDrawdown(bestDrawdown, 2)}</span>
          <span className={styles.tag}>
            组合 {formatCount(successfulCount)}/{formatCount(testedCount)}
          </span>
        </div>
      ) : null}

      <div className={styles.reportActions}>
        <button type="button" className={styles.inlineButton} onClick={handleExportJson} disabled={exportDisabled}>
          导出 JSON
        </button>
        <button type="button" className={styles.inlineButton} onClick={handleExportCsv} disabled={exportDisabled}>
          导出 CSV
        </button>
      </div>

      {sortedCombinations.length ? (
        <section className={styles.comboSection}>
          <h4>成功组合</h4>
          <div className={styles.comboList}>
            {sortedCombinations.map((combo, index) => (
              <SuccessfulCombinationCard
                key={`${combo.index}-${combo.feature ?? 'base'}`}
                combination={combo}
                index={index}
                taskId={report.taskId}
                onCopy={onCopy}
                onGenerate={async (payload, options) => {
                  setGeneratingIndex(index);
                  try {
                    await onGenerate(payload, options);
                  } finally {
                    setGeneratingIndex((current) => (current === index ? null : current));
                  }
                }}
                busy={generatingIndex === index}
              />
            ))}
          </div>
        </section>
      ) : null}

      {runtime ? (
        <section className={styles.runtimeSection}>
          <h4>{runtime.status === 'running' ? '运行进度' : '运行效率'}</h4>
          <div className={styles.tagList}>
            <span className={styles.tag}>
              {runtime.status === 'running' ? '预估总耗时' : '预期'} {formatDuration(runtime.expectedDurationSeconds)}
            </span>
            <span className={styles.tag}>
              {runtime.status === 'running' ? '已用时' : '实际'} {formatDuration(runtime.actualDurationSeconds)}
            </span>
            <span className={styles.tag}>
              {runtime.status === 'running' ? '速度' : '速率'} {formatNumber(runtime.testsPerSecond, 2)} 组/秒
            </span>
          </div>
          <p className={styles.subTitle}>
            {runtime.status === 'running' ? '预计组合' : '估算组合'} {formatCount(runtime.estimatedTotalCombinations)} ·{' '}
            {runtime.status === 'running' ? '已测组合' : '实测组合'} {formatCount(runtime.actualTotalCombinations)}
          </p>
        </section>
      ) : null}

      {distributions.length ? (
        <section className={styles.distributionSection}>
          <h4>收益分布</h4>
          <div className={styles.distributionGrid}>
            {distributions.map(({ config, histogram, distribution }) => {
              const counts = histogram
                .map((item) => (isRecord(item) ? toPositiveNumber(item.count) ?? 0 : 0))
                .map((item) => (item ?? 0));
              const maxCount = counts.reduce((acc, value) => (value > acc ? value : acc), 0);
              const ticks = calculateHistogramTicks(counts);
              const first = histogram.length ? toNumber(isRecord(histogram[0]) ? histogram[0].start : null) : null;
              const lastItem = histogram.length ? histogram[histogram.length - 1] : null;
              const last = histogram.length
                ? toNumber(isRecord(lastItem) ? lastItem.end : null)
                : null;
              return (
                <div key={config.title} className={styles.distributionCard}>
                  <div className={styles.distributionHeader}>
                    <h5>{config.title}</h5>
                    {distribution ? (
                      <div className={styles.tagList}>
                        {(['min', 'p25', 'p50', 'p75', 'max'] as const).map((key) => {
                          const label = config.labels[key] ?? key;
                          const value = toNumber(distribution?.[key]);
                          if (value === null) {
                            return null;
                          }
                          return (
                            <span key={key} className={styles.tag}>
                              {label} {config.valueFormatter(value)}
                            </span>
                          );
                        })}
                      </div>
                    ) : null}
                  </div>
                  {distribution?.mean !== undefined ? (
                    <p className={styles.subTitle}>{config.meanLabel} {config.valueFormatter(toNumber(distribution.mean))}</p>
                  ) : null}
                  {histogram.length ? (
                    <div className={styles.histogramWrapper}>
                      <div className={styles.histogramChart}>
                        <div className={styles.histogramAxis}>
                          {ticks.map((tick) => (
                            <span key={tick} className={styles.histogramTick}>
                              {tick}
                            </span>
                          ))}
                          <span className={styles.histogramAxisLabel}>组合数</span>
                        </div>
                        <div className={styles.histogramBars}>
                          {histogram.map((item, idx) => {
                            const count = counts[idx] ?? 0;
                            const normalized = maxCount ? Math.max((count / maxCount) * 100, 6) : 0;
                            return (
                              <div
                                key={idx}
                                className={styles.histogramBar}
                                style={{ height: `${normalized}%` }}
                                title={`${config.title}区间 ${config.bucketFormatter(
                                  toNumber(isRecord(item) ? item.start : null)
                                )} ~ ${config.bucketFormatter(toNumber(isRecord(item) ? item.end : null))} · ${count} 组`}
                              >
                                {count > 0 ? <span className={styles.histogramCount}>{count}</span> : null}
                              </div>
                            );
                          })}
                        </div>
                      </div>
                      <div className={styles.histogramScale}>
                        <span>{first !== null ? config.bucketFormatter(first) : ''}</span>
                        <span>{last !== null ? config.bucketFormatter(last) : ''}</span>
                      </div>
                    </div>
                  ) : (
                    <p className={styles.subTitle}>暂无 {config.title} 数据。</p>
                  )}
                </div>
              );
            })}
          </div>
        </section>
      ) : null}

      {summary?.conclusion ? (
        <section className={styles.conclusionSection}>
          <h4>结论</h4>
          <p className={styles.subTitle}>{String(summary.conclusion)}</p>
        </section>
      ) : null}

      {report.message ? <p className={styles.subTitle}>{report.message}</p> : null}

      {failReasons.length ? (
        <section className={styles.failSection}>
          <h4>失败组合</h4>
          <ul>
            {failReasons.map((reason) => (
              <li key={reason}>{reason}</li>
            ))}
          </ul>
        </section>
      ) : null}
    </article>
  );
};

const OptimizerPlanReportsModal = ({ open, onClose, plan, reports, reportsStatus, onRefresh }: OptimizerPlanReportsModalProps) => {
  const token = useAppSelector((state) => state.auth.token);
  const [stopping, setStopping] = useState<Record<string, boolean>>({});

  const handleRefresh = useCallback(async () => {
    try {
      await onRefresh();
    } catch (error) {
      console.warn('刷新报告列表失败：', error);
    }
  }, [onRefresh]);

  const handleStopTask = useCallback(
    async (taskId: string) => {
      if (!token) {
        if (typeof window !== 'undefined') {
          window.alert('缺少访问令牌，无法停止任务。');
        }
        return;
      }
      setStopping((prev) => ({ ...prev, [taskId]: true }));
      try {
        const accepted = await stopOptimizerTask(token, taskId);
        if (!accepted && typeof window !== 'undefined') {
          window.alert('该任务已完成或已停止。');
        }
        await onRefresh();
      } catch (error) {
        console.error('停止任务失败：', error);
        if (typeof window !== 'undefined') {
          window.alert('停止任务失败，请稍后重试。');
        }
      } finally {
        setStopping((prev) => ({ ...prev, [taskId]: false }));
      }
    },
    [onRefresh, token]
  );

  const handleCopy = useCallback(async (payload: CombinationPayload, type: 'base' | 'feature') => {
    try {
      const text = type === 'base' ? encodePayload(payload.base) : encodePayload(payload.features);
      await copyToClipboard(text);
      if (typeof window !== 'undefined' && window?.dispatchEvent) {
        window.dispatchEvent(new CustomEvent('optimizer:clipboard', { detail: { type } }));
      }
    } catch (error) {
      console.error('复制参数失败：', error);
      if (typeof window !== 'undefined') {
        window.alert('复制失败，请手动复制。');
      }
    }
  }, []);

  const handleGenerate = useCallback(
    async (payload: CombinationPayload, options: { defaultName: string; taskId: string }) => {
      if (!token) {
        if (typeof window !== 'undefined') {
          window.alert('缺少访问令牌，无法生成策略。');
        }
        return;
      }
      if (typeof window === 'undefined') {
        return;
      }
      const strategyName = window.prompt('请输入策略名称', options.defaultName);
      if (!strategyName) {
        return;
      }
      const trimmed = strategyName.trim();
      if (!trimmed) {
        window.alert('策略名称不能为空');
        return;
      }
      try {
        const response = await generateOptimizerStrategy(token, {
          strategyName: trimmed,
          planId: plan.id,
          taskId: options.taskId,
          baseParameters: payload.base,
          featureParameters: payload.features
        });
        if (typeof window !== 'undefined') {
          const filePath = response.filePath ?? '策略已生成';
          window.alert(`策略已生成：${filePath}`);
        }
      } catch (error) {
        console.error('生成策略失败：', error);
        if (typeof window !== 'undefined') {
          window.alert('策略生成失败，请稍后重试。');
        }
      }
    },
    [plan.id, token]
  );

  const statusLabel = useMemo(() => {
    if (reportsStatus === 'loading') {
      return '加载中...';
    }
    if (reportsStatus === 'failed') {
      return '加载失败';
    }
    return `${reports.length} 条记录`;
  }, [reports.length, reportsStatus]);

  const headerActions = (
    <button type="button" className={styles.headerButton} onClick={handleRefresh} disabled={reportsStatus === 'loading'}>
      {reportsStatus === 'loading' ? '刷新中...' : '刷新'}
    </button>
  );

  return (
    <Modal
      open={open}
      onClose={onClose}
      title={`${plan.name} - 报告列表`}
      subtitle={`标的：${plan.symbol} · 算法：${plan.algorithm}`}
      headerActions={headerActions}
      size="lg"
    >
      <div className={styles.modalBody}>
        <div className={styles.toolbar}>
          <span className={styles.statusLabel}>{statusLabel}</span>
          <span className={styles.statusHint}>执行记录会按时间倒序展示，最新任务位于最前。</span>
        </div>
        {reports.length === 0 ? (
          <div className={styles.emptyState}>
            <p>暂无报告记录，尝试运行计划后再查看。</p>
          </div>
        ) : (
          <div className={styles.reportList}>
            {reports.map((report) => (
              <ReportCard
                key={report.taskId}
                report={report}
                plan={plan}
                onStopTask={() => handleStopTask(report.taskId)}
                stopLoading={Boolean(stopping[report.taskId])}
                onCopy={handleCopy}
                onGenerate={handleGenerate}
              />
            ))}
          </div>
        )}
      </div>
    </Modal>
  );
};

export default OptimizerPlanReportsModal;
