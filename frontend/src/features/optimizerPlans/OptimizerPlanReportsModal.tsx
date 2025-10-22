import { useCallback, useEffect, useMemo, useState } from 'react';
import Modal from '@components/modals/Modal';
import type { OptimizerCombinationResult, OptimizerMetricSet } from '@features/optimizer/types';
import type { OptimizerPlan, OptimizerPlanReport } from './types';
import type { RequestStatus } from '@store/slices/optimizerSlice';
import { useAppSelector } from '@store/hooks';
import {
  downloadStreamedCombinationsDataset,
  fetchStreamedCombinationsSample,
  generateOptimizerStrategy,
  stopOptimizerTask
} from '@services/optimizerApi';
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

interface DistributionData {
  config: DistributionConfig;
  histogram: Record<string, unknown>[];
  distribution: Record<string, unknown> | null;
}

interface CombinationPayload {
  base: Record<string, unknown>;
  features: Record<string, Record<string, unknown>>;
}

interface ChunkEntry {
  index: number;
  status: 'completed' | 'running' | 'pending';
  percent: number | null;
  samples: number | null;
  updatedAt: string | null;
  completedAt: string | null;
  summary: Record<string, unknown>;
  combinationsUri: string | null;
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

const triggerBlobDownload = (blob: Blob, filename: string): void => {
  if (typeof document === 'undefined') {
    return;
  }
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  link.style.display = 'none';
  document.body.appendChild(link);
  link.click();
  requestAnimationFrame(() => {
    document.body.removeChild(link);
    URL.revokeObjectURL(url);
  });
};

const pickRuntimeSummary = (report: OptimizerPlanReport): RuntimeSummary | null => {
  const runtimeRecord = isRecord(report.runtime) ? report.runtime : null;
  const summaryRecord = report.summary as Record<string, unknown>;
  const summaryRuntimeRaw = summaryRecord['runtime'];
  const summaryRuntimeCandidate = isRecord(summaryRuntimeRaw)
    ? (summaryRuntimeRaw as Record<string, unknown>)
    : null;
  const runtime = runtimeRecord ?? summaryRuntimeCandidate;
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
  return report.summary ?? {};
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

const chunkStatusLabels: Record<ChunkEntry['status'], string> = {
  completed: '已完成',
  running: '进行中',
  pending: '等待中'
};

const chunkSummaryFields: Array<{
  key: string;
  label: string;
  formatter: (value: unknown) => string;
}> = [
  { key: 'best_score', label: '最佳评分', formatter: (value) => formatNumber(value, 3) },
  { key: 'bestSharpe', label: '最佳夏普', formatter: (value) => formatNumber(value, 3) },
  { key: 'best_sharpe', label: '最佳夏普', formatter: (value) => formatNumber(value, 3) },
  { key: 'best_max_drawdown', label: '最小回撤', formatter: (value) => formatDrawdown(value, 2) },
  { key: 'bestMaxDrawdown', label: '最小回撤', formatter: (value) => formatDrawdown(value, 2) },
  { key: 'successful_combinations', label: '成功组合', formatter: (value) => formatCount(value) },
  { key: 'tested_combinations', label: '测试组合', formatter: (value) => formatCount(value) }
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

const buildChunkEntries = (report: OptimizerPlanReport): ChunkEntry[] => {
  const { chunks, lastProgress, combinationsUri } = report;
  if (!chunks) {
    return [];
  }
  const progressMap = chunks.progress ?? {};
  const resultsMap = chunks.results ?? {};
  const completedSet = new Set<number>(chunks.completedChunks ?? []);
  const countCandidates: number[] = [];
  if (typeof chunks.count === 'number' && Number.isFinite(chunks.count)) {
    countCandidates.push(Math.max(0, Math.trunc(chunks.count)));
  }
  for (const key of Object.keys(progressMap)) {
    const numeric = toNumber(key);
    if (numeric != null) {
      countCandidates.push(Math.max(0, Math.trunc(numeric)));
    }
  }
  for (const key of Object.keys(resultsMap)) {
    const numeric = toNumber(key);
    if (numeric != null) {
      countCandidates.push(Math.max(0, Math.trunc(numeric)));
    }
  }
  completedSet.forEach((value) => countCandidates.push(Math.max(0, Math.trunc(value))));
  const total = countCandidates.length ? Math.max(...countCandidates) : 0;
  if (total <= 0) {
    return [];
  }
  const lastProgressRecord = lastProgress ?? null;
  const activeChunk = lastProgressRecord ? toNumber(lastProgressRecord.chunk ?? lastProgressRecord.current_chunk ?? lastProgressRecord.active) : null;

  const entries: ChunkEntry[] = [];
  for (let index = 1; index <= total; index += 1) {
    const key = String(index);
    const result = resultsMap[key] ?? null;
    const progress = progressMap[key] ?? null;
    const chunkUri =
      result?.combinationsUri ??
      progress?.combinationsUri ??
      chunks.combinationsUri ??
      combinationsUri ??
      null;

    const isActive = activeChunk === index;
    let percent = progress?.percent ?? null;
    if ((percent === null || percent === undefined) && isActive && lastProgressRecord) {
      const percentCandidate = toNumber(lastProgressRecord.percent ?? lastProgressRecord.progress);
      if (percentCandidate != null) {
        percent = percentCandidate <= 1 ? percentCandidate * 100 : percentCandidate;
      } else {
        const currentIndex = toNumber(lastProgressRecord.index);
        const totalCount = toNumber(lastProgressRecord.total ?? lastProgressRecord.chunks);
        if (currentIndex != null && totalCount) {
          percent = (currentIndex / totalCount) * 100;
        }
      }
    }
    if ((percent === null || percent === undefined) && result) {
      percent = 100;
    }
    if (percent != null) {
      percent = Math.max(0, Math.min(100, percent));
    }

    const updatedCandidate =
      progress?.updatedAt ??
      (isActive && lastProgressRecord
        ? typeof lastProgressRecord.updated_at === 'string'
          ? lastProgressRecord.updated_at
          : typeof lastProgressRecord.updatedAt === 'string'
            ? lastProgressRecord.updatedAt
            : null
        : null);

    const samplesCandidate =
      progress?.samples ??
      (isActive && lastProgressRecord
        ? toNumber(lastProgressRecord.samples ?? lastProgressRecord.evaluated)
        : null) ??
      result?.samples ??
      null;

    const status: ChunkEntry['status'] = result || completedSet.has(index)
      ? 'completed'
      : progress || isActive
        ? 'running'
        : 'pending';

    entries.push({
      index,
      status,
      percent: percent ?? null,
      samples: samplesCandidate != null ? samplesCandidate : null,
      updatedAt: typeof updatedCandidate === 'string' ? updatedCandidate : null,
      completedAt: result?.completedAt ?? null,
      summary: result?.summary ?? {},
      combinationsUri: chunkUri
    });
  }

  return entries;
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
  token,
  onStopTask,
  stopLoading,
  onCopy,
  onGenerate
}: {
  report: OptimizerPlanReport;
  plan: OptimizerPlan;
  token: string | null;
  onStopTask: () => Promise<void>;
  stopLoading: boolean;
  onCopy: (payload: CombinationPayload, type: 'base' | 'feature') => Promise<void>;
  onGenerate: (payload: CombinationPayload, options: { defaultName: string; taskId: string }) => Promise<void>;
}) => {
  const summary = resolveSummary(report);
  const runtime = pickRuntimeSummary(report);
  const failReasons = getFailReasons(report);
  const chunkEntries = useMemo(() => buildChunkEntries(report), [report]);
  const hasSummary = Object.keys(summary).length > 0;

  const [combosExpanded, setCombosExpanded] = useState(false);
  const [topCombos, setTopCombos] = useState<OptimizerCombinationResult[]>([]);
  const [topLoaded, setTopLoaded] = useState(false);
  const [topLoading, setTopLoading] = useState(false);
  const [topError, setTopError] = useState<string | null>(null);
  const [generatingIndex, setGeneratingIndex] = useState<number | null>(null);
  const [downloadState, setDownloadState] = useState<Record<string, boolean>>({});

  const initialCombos = useMemo(() => {
    return report.chunks?.staging?.combinations ?? [];
  }, [report.chunks?.staging?.combinations]);

  useEffect(() => {
    setCombosExpanded(false);
    setTopCombos([]);
    setTopLoaded(false);
    setTopError(null);
    setGeneratingIndex(null);
    setDownloadState({});
  }, [report.taskId]);

  const ensureTopCombos = useCallback(async () => {
    if (topLoaded || topLoading) {
      return;
    }
    setTopLoading(true);
    try {
      if (initialCombos.length) {
        setTopCombos(initialCombos);
      } else if (report.combinationsUri) {
        if (!token) {
          throw new Error('缺少访问令牌，无法加载组合。');
        }
        const combos = await fetchStreamedCombinationsSample(token, report.combinationsUri, { limit: 6 });
        setTopCombos(combos);
      } else {
        setTopCombos([]);
      }
      setTopError(null);
      setTopLoaded(true);
    } catch (error) {
      console.error('加载组合失败', error);
      setTopError(error instanceof Error ? error.message : '加载组合失败');
    } finally {
      setTopLoading(false);
    }
  }, [initialCombos, report.combinationsUri, token, topLoaded, topLoading]);

  useEffect(() => {
    if (combosExpanded) {
      void ensureTopCombos();
    }
  }, [combosExpanded, ensureTopCombos]);

  const displayCombos = useMemo(() => topCombos.slice(0, 3), [topCombos]);

  const bestScore = summary.best_score ?? summary.score ?? summary.objective_score;
  const bestSharpe = summary.best_sharpe ?? summary.bestSharpe;
  const bestDrawdown = summary.best_max_drawdown ?? summary.bestMaxDrawdown;
  const successfulCount = summary.successful_combinations ?? summary.successfulCombinations;
  const testedCount = summary.tested_combinations ?? summary.testedCombinations;

  const summaryCards = useMemo(() => {
    const cards: Array<{ label: string; value: string }> = [];
    if (bestScore !== undefined && bestScore !== null) {
      cards.push({ label: '最佳评分', value: formatNumber(bestScore, 3) });
    }
    if (bestSharpe !== undefined && bestSharpe !== null) {
      cards.push({ label: '最佳夏普', value: formatNumber(bestSharpe, 3) });
    }
    if (bestDrawdown !== undefined && bestDrawdown !== null) {
      cards.push({ label: '最小回撤', value: formatDrawdown(bestDrawdown, 2) });
    }
    if (successfulCount !== undefined && successfulCount !== null) {
      cards.push({ label: '成功组合', value: formatCount(successfulCount) });
    }
    if (testedCount !== undefined && testedCount !== null) {
      cards.push({ label: '测试组合', value: formatCount(testedCount) });
    }
    const samples = summary.samples ?? summary.total_samples ?? summary.sample_count;
    if (samples !== undefined && samples !== null) {
      cards.push({ label: '评估样本', value: formatCount(samples) });
    }
    return cards;
  }, [bestScore, bestSharpe, bestDrawdown, successfulCount, testedCount, summary]);

  const distributions = useMemo<DistributionData[]>(() => {
    return distributionConfigs
      .map((config) => {
        const histogramSource = summary[config.histogramKey];
        const distributionSource = summary[config.distributionKey];
        const histogram = Array.isArray(histogramSource)
          ? (histogramSource.filter((item): item is Record<string, unknown> => isRecord(item)) as Record<string, unknown>[])
          : [];
        const distribution = isRecord(distributionSource) ? distributionSource : null;
        if (!histogram.length && !distribution) {
          return null;
        }
        return { config, histogram, distribution };
      })
      .filter((entry): entry is DistributionData => Boolean(entry));
  }, [summary]);

  const handleDownload = useCallback(
    async (format: 'json' | 'csv', chunkIndex?: number, uriOverride?: string | null) => {
      if (!token) {
        if (typeof window !== 'undefined') {
          window.alert('缺少访问令牌，无法下载组合数据。');
        }
        return;
      }
      const sourceUri = uriOverride ?? report.combinationsUri;
      if (!sourceUri) {
        if (typeof window !== 'undefined') {
          window.alert('当前任务暂无可下载的组合数据。');
        }
        return;
      }
      const key = chunkIndex ? `chunk-${chunkIndex}-${format}` : `overall-${format}`;
      setDownloadState((prev) => ({ ...prev, [key]: true }));
      try {
        const result = await downloadStreamedCombinationsDataset(token, sourceUri, {
          format,
          chunk: chunkIndex ?? undefined
        });
        const fallbackName = chunkIndex
          ? `${plan.id}-${report.taskId}-chunk-${chunkIndex}.${format}`
          : `${plan.id}-${report.taskId}-combinations.${format}`;
        const filename = result.filename ?? fallbackName;
        triggerBlobDownload(result.blob, filename);
      } catch (error) {
        console.error('下载组合失败', error);
        if (typeof window !== 'undefined') {
          window.alert('下载组合失败，请稍后重试。');
        }
      } finally {
        setDownloadState((prev) => ({ ...prev, [key]: false }));
      }
    },
    [plan.id, report.combinationsUri, report.taskId, token]
  );

  const isDownloading = useCallback((key: string) => Boolean(downloadState[key]), [downloadState]);

  const sectionTitle = runtime?.status === 'running' ? '运行进度' : '运行效率';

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

      {report.message ? <p className={styles.subTitle}>{report.message}</p> : null}

      <section className={styles.summarySection}>
        {summaryCards.length ? (
          <div className={styles.summaryGrid}>
            {summaryCards.map((card) => (
              <div key={card.label} className={styles.summaryCard}>
                <span className={styles.summaryLabel}>{card.label}</span>
                <span className={styles.summaryValue}>{card.value}</span>
              </div>
            ))}
          </div>
        ) : hasSummary ? (
          <p className={styles.muted}>摘要中未提供结构化指标。</p>
        ) : (
          <p className={styles.muted}>暂无汇总指标。</p>
        )}

        {runtime ? (
          <div className={styles.runtimeGrid}>
            <div className={styles.runtimeCard}>
              <span className={styles.runtimeLabel}>状态</span>
              <span className={styles.runtimeValue}>
                {runtime.status === 'running' ? '进行中' : runtime.status || '未知'}
              </span>
            </div>
            <div className={styles.runtimeCard}>
              <span className={styles.runtimeLabel}>预估耗时</span>
              <span className={styles.runtimeValue}>{formatDuration(runtime.expectedDurationSeconds)}</span>
            </div>
            <div className={styles.runtimeCard}>
              <span className={styles.runtimeLabel}>实际耗时</span>
              <span className={styles.runtimeValue}>{formatDuration(runtime.actualDurationSeconds)}</span>
            </div>
            <div className={styles.runtimeCard}>
              <span className={styles.runtimeLabel}>测试速度</span>
              <span className={styles.runtimeValue}>{`${formatNumber(runtime.testsPerSecond, 2)} 组/秒`}</span>
            </div>
            <div className={styles.runtimeCard}>
              <span className={styles.runtimeLabel}>预估组合</span>
              <span className={styles.runtimeValue}>{formatCount(runtime.estimatedTotalCombinations)}</span>
            </div>
            <div className={styles.runtimeCard}>
              <span className={styles.runtimeLabel}>已测组合</span>
              <span className={styles.runtimeValue}>{formatCount(runtime.actualTotalCombinations)}</span>
            </div>
          </div>
        ) : null}
      </section>

      {chunkEntries.length ? (
        <section className={styles.chunkSection}>
          <div className={styles.sectionHeader}>
            <h4>任务进度</h4>
            {report.combinationsUri ? (
              <div className={styles.downloadGroup}>
                <button
                  type="button"
                  className={styles.inlineButton}
                  onClick={() => handleDownload('json')}
                  disabled={isDownloading('overall-json')}
                >
                  {isDownloading('overall-json') ? '下载中…' : '下载 JSON'}
                </button>
                <button
                  type="button"
                  className={styles.inlineButton}
                  onClick={() => handleDownload('csv')}
                  disabled={isDownloading('overall-csv')}
                >
                  {isDownloading('overall-csv') ? '下载中…' : '下载 CSV'}
                </button>
              </div>
            ) : null}
          </div>
          <ul className={styles.chunkList}>
            {chunkEntries.map((entry) => {
              const summaryValues: Array<{ label: string; value: string }> = [];
              const seenLabels = new Set<string>();
              chunkSummaryFields.forEach(({ key, label, formatter }) => {
                const normalisedKey = key.replace(/([A-Z])/g, '_$1').toLowerCase();
                const value =
                  entry.summary[key] ??
                  entry.summary[key.replace(/_/g, '')] ??
                  entry.summary[normalisedKey];
                if (value === undefined || value === null || seenLabels.has(label)) {
                  return;
                }
                summaryValues.push({ label, value: formatter(value) });
                seenLabels.add(label);
              });
              const chunkKeyJson = `chunk-${entry.index}-json`;
              const chunkKeyCsv = `chunk-${entry.index}-csv`;
              const chunkDownloadable = Boolean(entry.combinationsUri ?? report.combinationsUri);
              return (
                <li key={entry.index} className={styles.chunkCard}>
                  <div className={styles.chunkHeader}>
                    <div className={styles.chunkTitleGroup}>
                      <h5>Chunk {entry.index}</h5>
                      <span className={styles.statusPill} data-status={entry.status}>
                        {chunkStatusLabels[entry.status]}
                      </span>
                    </div>
                    <div
                      className={styles.progressBar}
                      role="progressbar"
                      aria-valuemin={0}
                      aria-valuemax={100}
                      aria-valuenow={entry.percent ?? 0}
                    >
                      <div className={styles.progressTrack}>
                        <div className={styles.progressValue} style={{ width: `${entry.percent ?? 0}%` }} />
                      </div>
                      <span className={styles.progressLabel}>
                        {entry.percent != null ? `${entry.percent.toFixed(1)}%` : '—'}
                      </span>
                    </div>
                  </div>
                  <div className={styles.chunkMeta}>
                    <span>采样 {entry.samples != null ? formatCount(entry.samples) : '—'}</span>
                    <span>最新 {formatTimestamp(entry.updatedAt)}</span>
                    <span>完成 {formatTimestamp(entry.completedAt)}</span>
                  </div>
                  {summaryValues.length ? (
                    <div className={styles.chunkSummary}>
                      {summaryValues.map((item) => (
                        <span key={item.label}>
                          {item.label} {item.value}
                        </span>
                      ))}
                    </div>
                  ) : null}
                  <div className={styles.chunkActions}>
                    <button
                      type="button"
                      className={styles.inlineButton}
                      onClick={() => handleDownload('json', entry.index, entry.combinationsUri)}
                      disabled={!chunkDownloadable || isDownloading(chunkKeyJson)}
                    >
                      {isDownloading(chunkKeyJson) ? '下载中…' : 'JSON'}
                    </button>
                    <button
                      type="button"
                      className={styles.inlineButton}
                      onClick={() => handleDownload('csv', entry.index, entry.combinationsUri)}
                      disabled={!chunkDownloadable || isDownloading(chunkKeyCsv)}
                    >
                      {isDownloading(chunkKeyCsv) ? '下载中…' : 'CSV'}
                    </button>
                  </div>
                </li>
              );
            })}
          </ul>
        </section>
      ) : null}

      <section className={styles.comboSection}>
        <div className={styles.sectionHeader}>
          <h4>Top 组合</h4>
          <button
            type="button"
            className={styles.inlineButton}
            onClick={() => setCombosExpanded((value) => !value)}
          >
            {combosExpanded ? '收起' : '展开'}
          </button>
        </div>
        {!combosExpanded ? (
          <p className={styles.muted}>展开以加载组合样本。</p>
        ) : topLoading ? (
          <div className={styles.loadingState}>组合加载中…</div>
        ) : topError ? (
          <div className={styles.errorState}>{topError}</div>
        ) : displayCombos.length ? (
          <div className={styles.comboList}>
            {displayCombos.map((combo, index) => (
              <SuccessfulCombinationCard
                key={`${combo.index}-${combo.feature ?? 'base'}-${index}`}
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
        ) : (
          <p className={styles.muted}>暂无组合样本。</p>
        )}
      </section>

      {runtime ? (
        <section className={styles.runtimeSection}>
          <h4>{sectionTitle}</h4>
          <div className={styles.tagList}>
            <span className={styles.tag}>预估耗时 {formatDuration(runtime.expectedDurationSeconds)}</span>
            <span className={styles.tag}>实际耗时 {formatDuration(runtime.actualDurationSeconds)}</span>
            <span className={styles.tag}>测试速度 {formatNumber(runtime.testsPerSecond, 2)} 组/秒</span>
          </div>
          <p className={styles.subTitle}>
            预估组合 {formatCount(runtime.estimatedTotalCombinations)} · 已测组合 {formatCount(runtime.actualTotalCombinations)}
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
                .map((item) => item ?? 0);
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
                        {Object.entries(config.labels).map(([key, label]) => {
                          const value = distribution?.[key];
                          return (
                            <span key={key} className={styles.tag}>
                              {label} {config.valueFormatter(toPositiveNumber(value))}
                            </span>
                          );
                        })}
                        {'mean' in distribution ? (
                          <span className={styles.tag}>
                            {config.meanLabel} {config.valueFormatter(toPositiveNumber(distribution.mean))}
                          </span>
                        ) : null}
                      </div>
                    ) : null}
                  </div>
                  <div className={styles.histogramWrapper}>
                    <div className={styles.histogramChart}>
                      <div className={styles.histogramAxis}>
                        {ticks.map((tick) => (
                          <span key={tick} className={styles.histogramTick}>
                            {tick}
                          </span>
                        ))}
                        <span className={styles.histogramAxisLabel}>频数</span>
                      </div>
                      <div className={styles.histogramBars}>
                        {histogram.map((bucket, index) => {
                          const count = toPositiveNumber(isRecord(bucket) ? bucket.count : null) ?? 0;
                          const percent = maxCount > 0 ? (count / maxCount) * 100 : 0;
                          const bucketLabel = isRecord(bucket)
                            ? `${config.bucketFormatter(toNumber(bucket.start))} ~ ${config.bucketFormatter(toNumber(bucket.end))}`
                            : `${index + 1}`;
                          return (
                            <div key={bucketLabel} className={styles.histogramBar} style={{ height: `${percent}%` }}>
                              <span className={styles.histogramCount}>{count}</span>
                            </div>
                          );
                        })}
                      </div>
                    </div>
                    <div className={styles.histogramScale}>
                      <span>{first != null ? config.bucketFormatter(first) : '最小'}</span>
                      <span>{last != null ? config.bucketFormatter(last) : '最大'}</span>
                    </div>
                  </div>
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
                token={token}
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
