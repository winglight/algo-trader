import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { OptimizerDomCoverageEntry } from '@features/optimizer/types';
import { fetchOptimizerDomCoverage } from '@services/optimizerApi';

export type ParameterAnalysis = {
  lengths: number[];
  dimension: number;
  warnings: string[];
};

export const DAY_IN_MS = 24 * 60 * 60 * 1000;

export const parseDateOnly = (value: string | null | undefined): number | null => {
  if (!value || !/^\d{4}-\d{2}-\d{2}$/.test(value)) {
    return null;
  }
  const timestamp = Date.parse(`${value}T00:00:00.000Z`);
  return Number.isNaN(timestamp) ? null : timestamp;
};

export const analyzeBaseParameterText = (text: string): ParameterAnalysis => {
  try {
    const parsed = JSON.parse(text);
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      return { lengths: [], dimension: 0, warnings: ['基础参数 JSON 需为对象，已忽略。'] };
    }
    const entries = Object.entries(parsed as Record<string, unknown>);
    if (entries.length === 0) {
      return { lengths: [], dimension: 0, warnings: ['基础参数 JSON 为空，无法估算组合数。'] };
    }
    const lengths: number[] = [];
    let invalidCount = 0;
    entries.forEach(([, value]) => {
      if (Array.isArray(value) && value.length > 0) {
        lengths.push(value.length);
      } else {
        invalidCount += 1;
      }
    });
    const warnings: string[] = [];
    if (invalidCount > 0) {
      warnings.push(`有 ${invalidCount} 个基础参数项无效，已忽略。`);
    }
    if (lengths.length === 0) {
      warnings.push('未找到有效的基础参数数组。');
    }
    return { lengths, dimension: lengths.length, warnings };
  } catch (error) {
    return {
      lengths: [],
      dimension: 0,
      warnings: ['基础参数 JSON 解析失败，无法估算组合数。']
    };
  }
};

export const analyzeFeatureParameterText = (text: string): ParameterAnalysis => {
  if (!text.trim()) {
    return { lengths: [], dimension: 0, warnings: [] };
  }
  try {
    const parsed = JSON.parse(text);
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      return { lengths: [], dimension: 0, warnings: ['特征参数 JSON 需为对象，已忽略。'] };
    }
    const entries = Object.entries(parsed as Record<string, unknown>);
    if (entries.length === 0) {
      return { lengths: [], dimension: 0, warnings: [] };
    }
    const lengths: number[] = [];
    let invalidMetricCount = 0;
    let invalidFieldCount = 0;
    entries.forEach(([, config]) => {
      if (!config || typeof config !== 'object' || Array.isArray(config)) {
        invalidMetricCount += 1;
        return;
      }
      Object.values(config as Record<string, unknown>).forEach((value) => {
        if (Array.isArray(value) && value.length > 0) {
          lengths.push(value.length);
        } else {
          invalidFieldCount += 1;
        }
      });
    });
    const warnings: string[] = [];
    if (invalidMetricCount > 0) {
      warnings.push(`有 ${invalidMetricCount} 个特征指标配置无效，已忽略。`);
    }
    if (invalidFieldCount > 0) {
      warnings.push(`有 ${invalidFieldCount} 个特征参数项无效，已忽略。`);
    }
    return { lengths, dimension: lengths.length, warnings };
  } catch (error) {
    return {
      lengths: [],
      dimension: 0,
      warnings: ['特征参数 JSON 解析失败，无法估算组合数。']
    };
  }
};

export const analyzeBaseParameters = (
  parameters: Record<string, unknown> | null | undefined
): ParameterAnalysis => {
  if (!parameters) {
    return { lengths: [], dimension: 0, warnings: [] };
  }
  const entries = Object.entries(parameters);
  if (entries.length === 0) {
    return { lengths: [], dimension: 0, warnings: [] };
  }
  const lengths: number[] = [];
  let invalidCount = 0;
  entries.forEach(([, value]) => {
    if (Array.isArray(value) && value.length > 0) {
      lengths.push(value.length);
    } else {
      invalidCount += 1;
    }
  });
  const warnings: string[] = [];
  if (invalidCount > 0) {
    warnings.push(`有 ${invalidCount} 个基础参数项无效，已忽略。`);
  }
  if (lengths.length === 0 && invalidCount === 0) {
    warnings.push('未找到有效的基础参数数组。');
  }
  return { lengths, dimension: lengths.length, warnings };
};

export const analyzeFeatureParameters = (
  parameters: Record<string, Record<string, unknown>> | null | undefined
): ParameterAnalysis => {
  if (!parameters) {
    return { lengths: [], dimension: 0, warnings: [] };
  }
  const entries = Object.values(parameters);
  if (entries.length === 0) {
    return { lengths: [], dimension: 0, warnings: [] };
  }
  const lengths: number[] = [];
  let invalidMetricCount = 0;
  let invalidFieldCount = 0;
  entries.forEach((config) => {
    if (!config || typeof config !== 'object') {
      invalidMetricCount += 1;
      return;
    }
    Object.values(config).forEach((value) => {
      if (Array.isArray(value) && value.length > 0) {
        lengths.push(value.length);
      } else {
        invalidFieldCount += 1;
      }
    });
  });
  const warnings: string[] = [];
  if (invalidMetricCount > 0) {
    warnings.push(`有 ${invalidMetricCount} 个特征指标配置无效，已忽略。`);
  }
  if (invalidFieldCount > 0) {
    warnings.push(`有 ${invalidFieldCount} 个特征参数项无效，已忽略。`);
  }
  return { lengths, dimension: lengths.length, warnings };
};

const computeSamplesInRange = (
  coverage: OptimizerDomCoverageEntry[] | null,
  range: { startMs: number; endMs: number; durationMs: number }
): { samples: number | null; overlapRatio: number | null } => {
  if (!coverage || coverage.length === 0) {
    return { samples: null, overlapRatio: null };
  }
  let accumulatedSamples = 0;
  let accumulatedDuration = 0;
  coverage.forEach((entry) => {
    if (!entry.startAt || !entry.endAt) {
      return;
    }
    const startMs = Date.parse(entry.startAt);
    const endMs = Date.parse(entry.endAt);
    if (!Number.isFinite(startMs) || !Number.isFinite(endMs) || endMs <= startMs) {
      return;
    }
    const overlapStart = Math.max(startMs, range.startMs);
    const overlapEnd = Math.min(endMs, range.endMs);
    if (overlapEnd <= overlapStart) {
      return;
    }
    const coverageDuration = endMs - startMs;
    if (coverageDuration <= 0) {
      return;
    }
    const overlapDuration = overlapEnd - overlapStart;
    accumulatedDuration += overlapDuration;
    accumulatedSamples += Math.round((entry.samples * overlapDuration) / coverageDuration);
  });
  if (accumulatedDuration <= 0) {
    return { samples: 0, overlapRatio: 0 };
  }
  const overlapRatio = range.durationMs > 0 ? Math.min(1, accumulatedDuration / range.durationMs) : null;
  return {
    samples: accumulatedSamples,
    overlapRatio
  };
};

export type PlanRangeStatsContext = 'form' | 'detail';

export interface PlanRangeStats {
  rangeDays: number | null;
  samples: number | null;
  overlapRatio: number | null;
  baseMetricCount: number;
  featureMetricCount: number;
  totalMetricCount: number;
  combinationCount: bigint | null;
  parameterDimension: number;
  statusMessages: Array<{ type: 'info' | 'warning' | 'error'; text: string }>;
}

interface BuildStatsOptions {
  token: string | null;
  symbol: string;
  startDate: string | null | undefined;
  endDate: string | null | undefined;
  baseMetrics: string[];
  featureMetrics: string[];
  baseAnalysis: ParameterAnalysis;
  featureAnalysis: ParameterAnalysis;
  rangeConfirmedAt: number | null;
  lastConfirmedSymbol: string | null;
  domCoverage: OptimizerDomCoverageEntry[] | null;
  domCoverageStatus: 'idle' | 'loading' | 'succeeded' | 'failed';
  domCoverageError: string | null;
  context: PlanRangeStatsContext;
}

const buildStats = ({
  token,
  symbol,
  startDate,
  endDate,
  baseMetrics,
  featureMetrics,
  baseAnalysis,
  featureAnalysis,
  rangeConfirmedAt,
  lastConfirmedSymbol,
  domCoverage,
  domCoverageStatus,
  domCoverageError,
  context
}: BuildStatsOptions): PlanRangeStats => {
  const trimmedSymbol = symbol.trim().toUpperCase();
  const rangeStart = parseDateOnly(startDate);
  const rangeEnd = parseDateOnly(endDate);
  const hasRange = rangeStart !== null && rangeEnd !== null && rangeEnd >= rangeStart;
  const range = hasRange
    ? {
        startMs: rangeStart!,
        endMs: rangeEnd! + DAY_IN_MS,
        durationMs: rangeEnd! + DAY_IN_MS - rangeStart!
      }
    : null;

  const baseMetricCount = baseMetrics.length;
  const featureMetricCount = featureMetrics.length;
  const totalMetricCount = baseMetricCount + featureMetricCount;

  const parameterLengths = [...baseAnalysis.lengths, ...featureAnalysis.lengths];
  const parameterDimension = baseAnalysis.dimension + featureAnalysis.dimension;
  const combinationCount = parameterLengths.length
    ? parameterLengths.reduce<bigint>((accumulator, value) => accumulator * BigInt(value), 1n)
    : null;

  const hasConfirmedSymbol =
    rangeConfirmedAt !== null && trimmedSymbol && lastConfirmedSymbol === trimmedSymbol;
  let samples: number | null = null;
  let overlapRatio: number | null = null;
  if (hasConfirmedSymbol && range) {
    const sampleResult = computeSamplesInRange(domCoverage, range);
    samples = sampleResult.samples;
    overlapRatio = sampleResult.overlapRatio;
  }

  const rangeDays = range ? Math.round(range.durationMs / DAY_IN_MS) : null;

  const statusMessages: Array<{ type: 'info' | 'warning' | 'error'; text: string }> = [];
  if (context === 'form') {
    if (!trimmedSymbol) {
      statusMessages.push({ type: 'info', text: '请输入标的后点击“计算统计”。' });
    }
    if (!token) {
      statusMessages.push({ type: 'info', text: '访客模式下无法获取 DOM 覆盖数据。' });
    }
    if (!range) {
      statusMessages.push({ type: 'info', text: '请填写有效的开始/结束日期以估算样本量。' });
    }
    if (!hasConfirmedSymbol && trimmedSymbol) {
      statusMessages.push({ type: 'info', text: '尚未确认区间，点击“计算统计”以刷新统计。' });
    }
  } else {
    if (!trimmedSymbol) {
      statusMessages.push({ type: 'warning', text: '计划缺少标的符号，无法估算样本量。' });
    }
    if (!range) {
      statusMessages.push({ type: 'info', text: '计划缺少有效的开始和结束日期。' });
    }
    if (!token) {
      statusMessages.push({ type: 'info', text: '访客模式下无法查看 DOM 覆盖详情。' });
    }
  }

  if (domCoverageStatus === 'loading') {
    statusMessages.push({ type: 'info', text: '正在获取 DOM 覆盖信息...' });
  }
  if (domCoverageStatus === 'failed' && domCoverageError) {
    statusMessages.push({ type: 'error', text: domCoverageError });
  }
  if (
    domCoverageStatus === 'succeeded' &&
    hasConfirmedSymbol &&
    range &&
    (!domCoverage || domCoverage.length === 0)
  ) {
    statusMessages.push({ type: 'warning', text: '当前标的暂无 DOM 覆盖数据。' });
  }
  if (overlapRatio !== null && overlapRatio < 1) {
    statusMessages.push({
      type: 'warning',
      text: `所选区间仅覆盖 ${(overlapRatio * 100).toFixed(1)}% 的 DOM 数据。`
    });
  }
  [...baseAnalysis.warnings, ...featureAnalysis.warnings].forEach((message) => {
    if (message) {
      statusMessages.push({ type: 'warning', text: message });
    }
  });

  return {
    rangeDays,
    samples,
    overlapRatio,
    baseMetricCount,
    featureMetricCount,
    totalMetricCount,
    combinationCount,
    parameterDimension,
    statusMessages
  };
};

export interface UsePlanRangeStatsOptions {
  token: string | null;
  symbol: string;
  startDate: string | null | undefined;
  endDate: string | null | undefined;
  baseMetrics: string[];
  featureMetrics: string[];
  baseParametersText?: string;
  featureParametersText?: string;
  baseParameters?: Record<string, unknown> | null;
  featureParameters?: Record<string, Record<string, unknown>> | null;
  context?: PlanRangeStatsContext;
  autoConfirm?: boolean;
}

export interface UsePlanRangeStatsResult {
  stats: PlanRangeStats;
  domCoverage: OptimizerDomCoverageEntry[] | null;
  domCoverageStatus: 'idle' | 'loading' | 'succeeded' | 'failed';
  domCoverageError: string | null;
  rangeConfirmedAt: number | null;
  confirmRange: (options?: { force?: boolean }) => void;
  refreshCoverage: () => void;
  invalidateRange: () => void;
}

export const usePlanRangeStats = ({
  token,
  symbol,
  startDate,
  endDate,
  baseMetrics,
  featureMetrics,
  baseParametersText,
  featureParametersText,
  baseParameters,
  featureParameters,
  context = 'form',
  autoConfirm = false
}: UsePlanRangeStatsOptions): UsePlanRangeStatsResult => {
  const [domCoverage, setDomCoverage] = useState<OptimizerDomCoverageEntry[] | null>(null);
  const [domCoverageStatus, setDomCoverageStatus] = useState<'idle' | 'loading' | 'succeeded' | 'failed'>(
    'idle'
  );
  const [domCoverageError, setDomCoverageError] = useState<string | null>(null);
  const [rangeConfirmedAt, setRangeConfirmedAt] = useState<number | null>(null);
  const lastConfirmedSymbolRef = useRef<string | null>(null);
  const domCoverageCacheRef = useRef<Map<string, OptimizerDomCoverageEntry[]>>(new Map());

  const trimmedSymbol = symbol.trim().toUpperCase();

  const baseAnalysis = useMemo(() => {
    if (baseParametersText != null) {
      return analyzeBaseParameterText(baseParametersText);
    }
    return analyzeBaseParameters(baseParameters ?? {});
  }, [baseParametersText, baseParameters]);

  const featureAnalysis = useMemo(() => {
    if (featureParametersText != null) {
      return analyzeFeatureParameterText(featureParametersText);
    }
    return analyzeFeatureParameters(featureParameters ?? {});
  }, [featureParametersText, featureParameters]);

  const loadDomCoverage = useCallback(
    async (targetSymbol: string, options?: { force?: boolean }) => {
      const normalized = targetSymbol.trim().toUpperCase();
      if (!normalized) {
        setDomCoverage(null);
        setDomCoverageStatus('idle');
        setDomCoverageError(null);
        return null;
      }
      if (!token) {
        setDomCoverageStatus('failed');
        setDomCoverageError('访客模式下无法获取 DOM 覆盖数据。');
        return null;
      }
      if (!options?.force) {
        const cached = domCoverageCacheRef.current.get(normalized);
        if (cached) {
          setDomCoverage(cached);
          setDomCoverageStatus('succeeded');
          setDomCoverageError(null);
          return cached;
        }
      }
      setDomCoverageStatus('loading');
      setDomCoverageError(null);
      try {
        const response = await fetchOptimizerDomCoverage(token, normalized, 1);
        domCoverageCacheRef.current.set(normalized, response);
        setDomCoverage(response);
        setDomCoverageStatus('succeeded');
        return response;
      } catch (coverageError) {
        setDomCoverageStatus('failed');
        setDomCoverageError(
          coverageError instanceof Error ? coverageError.message : '获取 DOM 覆盖失败，请稍后重试。'
        );
        return null;
      }
    },
    [token]
  );

  const confirmRange = useCallback(
    (options?: { force?: boolean }) => {
      const normalized = trimmedSymbol;
      if (!normalized) {
        setDomCoverageStatus('failed');
        setDomCoverageError(
          context === 'detail' ? '计划缺少标的符号，无法获取 DOM 覆盖。' : '请先输入标的符号。'
        );
        return;
      }
      if (!token) {
        setDomCoverageStatus('failed');
        setDomCoverageError('访客模式下无法获取 DOM 覆盖数据。');
        return;
      }
      setRangeConfirmedAt(Date.now());
      lastConfirmedSymbolRef.current = normalized;
      void loadDomCoverage(normalized, { force: options?.force });
    },
    [context, loadDomCoverage, token, trimmedSymbol]
  );

  const refreshCoverage = useCallback(() => {
    confirmRange({ force: true });
  }, [confirmRange]);

  const invalidateRange = useCallback(() => {
    setRangeConfirmedAt(null);
  }, []);

  useEffect(() => {
    if (!trimmedSymbol) {
      setDomCoverage(null);
      setDomCoverageStatus('idle');
      setDomCoverageError(null);
    }
  }, [trimmedSymbol]);

  useEffect(() => {
    if (!autoConfirm) {
      return;
    }
    if (!trimmedSymbol || !token) {
      return;
    }
    confirmRange();
  }, [autoConfirm, confirmRange, token, trimmedSymbol]);

  const stats = useMemo(
    () =>
      buildStats({
        token,
        symbol,
        startDate,
        endDate,
        baseMetrics,
        featureMetrics,
        baseAnalysis,
        featureAnalysis,
        rangeConfirmedAt,
        lastConfirmedSymbol: lastConfirmedSymbolRef.current,
        domCoverage,
        domCoverageStatus,
        domCoverageError,
        context
      }),
    [
      baseAnalysis,
      baseMetrics,
      context,
      domCoverage,
      domCoverageError,
      domCoverageStatus,
      endDate,
      featureAnalysis,
      featureMetrics,
      rangeConfirmedAt,
      startDate,
      symbol,
      token
    ]
  );

  return {
    stats,
    domCoverage,
    domCoverageStatus,
    domCoverageError,
    rangeConfirmedAt,
    confirmRange,
    refreshCoverage,
    invalidateRange
  };
};
