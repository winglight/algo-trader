import { FormEvent, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { OptimizerDomCoverageEntry } from '@features/optimizer/types';
import type { OptimizerPlan } from './types';
import type {
  OptimizerMetadata,
  OptimizerPlanMutationParams
} from '@services/optimizerApi';
import {
  fetchOptimizerDomCoverage,
  fetchOptimizerMetadata,
  fetchOptimizerPlanDataRange
} from '@services/optimizerApi';
import { useAppSelector } from '@store/hooks';
import styles from './OptimizerPlanForm.module.css';

interface OptimizerPlanFormProps {
  plan?: OptimizerPlan | null;
  submitting?: boolean;
  submitLabel?: string;
  error?: string | null;
  onSubmit: (params: OptimizerPlanMutationParams) => Promise<void> | void;
  onCancel?: () => void;
}

const DEFAULT_BASE_PARAMETER_TEMPLATE: Record<string, unknown[]> = {
  long_thresholds: [0.75, 0.8, 0.85],
  short_thresholds: [-0.75, -0.8, -0.85],
  persistence_seconds: [2, 3, 4],
  cooldown_threshold: [0, 0.1, 0.2],
  window: [8000, 10000, 12000],
  max_levels: [20, 30, 40],
  depth_rows: [5, 10, 15]
};

const BASE_METRIC_PARAMETER_TEMPLATES: Record<string, Record<string, unknown[]>> = {
  obi5: {
    obi5_threshold: [0.55, 0.6, 0.65],
    obi5_window_seconds: [10, 20, 30]
  },
  ofi: {
    ofi_threshold: [0.0, 0.05, 0.1],
    ofi_window_seconds: [10, 20, 30]
  },
  trend_score: {
    trend_score_long: [0.7, 0.8, 0.9],
    trend_score_short: [-0.7, -0.8, -0.9],
    trend_smoothing_window: [30, 45, 60]
  },
  cvd: {
    cvd_delta: [400, 600, 800],
    cvd_window_seconds: [20, 30, 45]
  },
  mid_price: {
    mid_price_offset_ticks: [0.5, 1, 1.5]
  },
  bid_volume: {
    bid_volume_threshold: [200, 300, 400],
    bid_volume_window_seconds: [5, 10, 15]
  },
  ask_volume: {
    ask_volume_threshold: [150, 225, 300],
    ask_volume_window_seconds: [5, 10, 15]
  },
  delta_volume: {
    delta_volume_threshold: [100, 150, 200],
    delta_volume_window_seconds: [10, 20, 30]
  }
};

const FEATURE_PARAMETER_TEMPLATES: Record<string, Record<string, unknown[]>> = {
  stacking: {
    intensity: [0.3, 0.35, 0.4],
    min_depth: [40, 60, 80]
  },
  pulling: {
    intensity: [0.25, 0.3, 0.35],
    min_depth: [20, 30, 40]
  },
  wall: {
    strength: [0.3, 0.4, 0.5],
    min_size: [60, 80, 100]
  },
  cancel_rate: {
    rate: [1.0, 1.2, 1.4]
  },
  absorption: {
    index: [0.5, 0.6, 0.7]
  },
  sweep: {
    intensity: [0.6, 0.7, 0.8]
  },
  fake_breakout: {
    prob: [0.55, 0.65, 0.75]
  },
  wall_pull_no_follow: {
    score: [0.5, 0.6, 0.7]
  },
  obi_ofi_reversal: {
    score: [0.65, 0.75, 0.85]
  },
  spread: {
    delta_ticks: [1, 2, 3]
  },
  pressure_ratio: {
    pressure_ratio_threshold: [1.05, 1.1, 1.15],
    pressure_ratio_window_seconds: [15, 30, 45]
  },
  order_imbalance: {
    order_imbalance_threshold: [0.1, 0.15, 0.2],
    order_imbalance_window_seconds: [10, 20, 30]
  },
  sweep_rate: {
    sweep_rate_threshold: [0.2, 0.3, 0.4],
    sweep_rate_window_seconds: [5, 10, 15]
  },
  depth_score: {
    depth_score_threshold: [0.45, 0.55, 0.65],
    depth_score_window_seconds: [10, 20, 30]
  }
};

const METRIC_LABELS: Record<string, string> = {
  obi5: '订单簿不平衡 (OBI5)',
  ofi: '订单流差 (OFI)',
  trend_score: '趋势评分',
  cvd: '累计成交量差 (CVD)',
  mid_price: '中间价',
  bid_volume: '买盘体量',
  ask_volume: '卖盘体量',
  delta_volume: '成交量差值',
  stacking: '堆单强度',
  pulling: '撤单强度',
  wall: '墙单强度',
  cancel_rate: '撤单速率',
  absorption: '吸收指数',
  sweep: '扫单检测',
  fake_breakout: '假突破启发式',
  wall_pull_no_follow: '撤墙+无跟随',
  obi_ofi_reversal: 'OBI/OFI 快速反转',
  spread: '价差变化',
  pressure_ratio: '买卖压力比',
  order_imbalance: '订单不平衡',
  sweep_rate: '扫单速率',
  depth_score: '深度得分'
};

const clone = <T,>(value: T): T => {
  return JSON.parse(JSON.stringify(value ?? {}));
};

const stringify = (value: Record<string, unknown>): string => JSON.stringify(value, null, 2);

const formatDateInput = (value: string | null | undefined): string => {
  if (!value) {
    return '';
  }
  const trimmed = value.trim();
  if (!trimmed) {
    return '';
  }
  if (/^\d{4}-\d{2}-\d{2}$/.test(trimmed)) {
    return trimmed;
  }
  const parsed = new Date(trimmed);
  if (!Number.isNaN(parsed.getTime())) {
    return parsed.toISOString().slice(0, 10);
  }
  const [datePart] = trimmed.split('T');
  return /^\d{4}-\d{2}-\d{2}$/.test(datePart) ? datePart : '';
};

const formatDateToISODate = (date: Date): string => date.toISOString().slice(0, 10);

const clampToMonth = (year: number, monthIndex: number, day: number): Date => {
  const daysInTargetMonth = new Date(Date.UTC(year, monthIndex + 1, 0)).getUTCDate();
  const clampedDay = Math.min(day, daysInTargetMonth);
  return new Date(Date.UTC(year, monthIndex, clampedDay));
};

export const resolveDefaultDateRange = (): { startDate: string; endDate: string } => {
  const now = new Date();
  const start = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate()));
  const startDate = formatDateToISODate(start);

  const targetMonthIndex = start.getUTCMonth() + 1;
  const targetYear = start.getUTCFullYear() + Math.floor(targetMonthIndex / 12);
  const normalizedMonthIndex = targetMonthIndex % 12;
  const end = clampToMonth(targetYear, normalizedMonthIndex, start.getUTCDate());

  return {
    startDate,
    endDate: formatDateToISODate(end)
  };
};

const normalizeSelection = (value: unknown): string[] => {
  if (!Array.isArray(value)) {
    return [];
  }
  return value
    .map((entry) => (typeof entry === 'string' ? entry : String(entry)))
    .map((entry) => entry.trim())
    .filter((entry) => entry.length > 0);
};

const DAY_IN_MS = 24 * 60 * 60 * 1000;
const DEFAULT_FREQUENCY_MINUTES = 1440;

const parseDateOnly = (value: string | null | undefined): number | null => {
  if (!value || !/^\d{4}-\d{2}-\d{2}$/.test(value)) {
    return null;
  }
  const timestamp = Date.parse(`${value}T00:00:00.000Z`);
  return Number.isNaN(timestamp) ? null : timestamp;
};

const formatBigInt = (value: bigint): string => {
  const text = value.toString();
  return text.replace(/\B(?=(\d{3})+(?!\d))/g, ',');
};

const formatNumber = (value: number): string => {
  return Number.isFinite(value) ? value.toLocaleString() : '--';
};

type ParameterAnalysis = {
  lengths: number[];
  dimension: number;
  warnings: string[];
};

const analyzeBaseParameterText = (text: string): ParameterAnalysis => {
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

const analyzeFeatureParameterText = (text: string): ParameterAnalysis => {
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

type ClipboardEventLike = {
  isTrusted?: boolean;
  nativeEvent?: { isTrusted?: boolean } | null;
  clipboardData?: Pick<DataTransfer, 'types' | 'getData'>;
};

const hasPlainTextType = (types?: DataTransfer['types'] | readonly string[]): boolean => {
  if (!types) {
    return false;
  }
  if (Array.isArray(types)) {
    return types.includes('text/plain');
  }
  const domStringList = types as unknown as DOMStringList;
  if (typeof domStringList?.contains === 'function') {
    return domStringList.contains('text/plain');
  }
  const typeSet = types as unknown as { has?: (value: string) => boolean };
  if (typeof typeSet?.has === 'function') {
    return typeSet.has('text/plain');
  }
  return false;
};

const isUserInitiatedPaste = ({ isTrusted, nativeEvent }: ClipboardEventLike): boolean => {
  if (typeof isTrusted === 'boolean') {
    return isTrusted;
  }
  if (nativeEvent && typeof nativeEvent.isTrusted === 'boolean') {
    return nativeEvent.isTrusted;
  }
  return false;
};

export const getTrustedClipboardText = (event: ClipboardEventLike): string | null => {
  if (!isUserInitiatedPaste(event)) {
    return null;
  }
  const clipboardData = event.clipboardData;
  if (!clipboardData || !hasPlainTextType(clipboardData.types)) {
    return null;
  }
  const text = clipboardData.getData('text/plain');
  if (!text) {
    return null;
  }
  const trimmed = text.trim();
  return trimmed.length > 0 ? trimmed : null;
};

const safeParseObject = (text: string, fallback: Record<string, unknown>): Record<string, unknown> => {
  if (!text.trim()) {
    return clone(fallback);
  }
  try {
    const parsed = JSON.parse(text);
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      return clone(fallback);
    }
    return parsed as Record<string, unknown>;
  } catch (error) {
    return clone(fallback);
  }
};

const safeParseFeatureObject = (
  text: string
): Record<string, Record<string, unknown>> => {
  const parsed = safeParseObject(text, {});
  const features: Record<string, Record<string, unknown>> = {};
  for (const [metric, payload] of Object.entries(parsed)) {
    if (payload && typeof payload === 'object' && !Array.isArray(payload)) {
      features[metric] = payload as Record<string, unknown>;
    }
  }
  return features;
};

const buildParameterTemplates = (
  selectedBaseMetrics: string[],
  selectedFeatureMetrics: string[]
): { base: Record<string, unknown[]>; features: Record<string, Record<string, unknown[]>> } => {
  const base = clone(DEFAULT_BASE_PARAMETER_TEMPLATE);
  selectedBaseMetrics.forEach((metric) => {
    const template = BASE_METRIC_PARAMETER_TEMPLATES[metric];
    if (!template) {
      return;
    }
    Object.entries(template).forEach(([key, value]) => {
      base[key] = clone(value);
    });
  });
  const features: Record<string, Record<string, unknown[]>> = {};
  selectedFeatureMetrics.forEach((metric) => {
    const template = FEATURE_PARAMETER_TEMPLATES[metric];
    features[metric] = template ? clone(template) : {};
  });
  return { base, features };
};

const mergeFeatureTemplates = (
  selectedFeatureMetrics: string[],
  currentFeatures: Record<string, Record<string, unknown>>,
  templateFeatures: Record<string, Record<string, unknown[]>>
): Record<string, Record<string, unknown>> => {
  const merged: Record<string, Record<string, unknown>> = {};
  selectedFeatureMetrics.forEach((metric) => {
    const template = templateFeatures[metric] ? clone(templateFeatures[metric]) : {};
    const existing = currentFeatures[metric] ?? {};
    merged[metric] = { ...template, ...existing };
  });
  return merged;
};

const parseBaseParameters = (text: string): Record<string, unknown[]> => {
  const payload = safeParseObject(text, {});
  const entries = Object.entries(payload);
  if (entries.length === 0) {
    throw new Error('基础参数 JSON 需至少包含一项');
  }
  const normalized: Record<string, unknown[]> = {};
  for (const [key, value] of entries) {
    if (!Array.isArray(value) || value.length === 0) {
      throw new Error(`基础参数 ${key} 需为非空数组`);
    }
    normalized[key] = value;
  }
  return normalized;
};

const parseFeatureParameters = (
  text: string
): Record<string, Record<string, unknown[]>> => {
  const payload = safeParseObject(text || '{}', {});
  const normalized: Record<string, Record<string, unknown[]>> = {};
  for (const [metric, rawConfig] of Object.entries(payload)) {
    if (!rawConfig || typeof rawConfig !== 'object' || Array.isArray(rawConfig)) {
      throw new Error(`特征参数 ${metric} 需为对象`);
    }
    const configEntries: Record<string, unknown[]> = {};
    for (const [key, rawValues] of Object.entries(rawConfig as Record<string, unknown>)) {
      if (!Array.isArray(rawValues) || rawValues.length === 0) {
        throw new Error(`特征参数 ${metric}.${key} 需为非空数组`);
      }
      configEntries[key] = rawValues;
    }
    normalized[metric] = configEntries;
  }
  return normalized;
};

const mergeMetricOptions = (available: string[], selected: string[]): string[] => {
  const seen = new Set(available);
  const result = [...available];
  selected.forEach((metric) => {
    if (!seen.has(metric)) {
      seen.add(metric);
      result.push(metric);
    }
  });
  return result;
};

const resolveHistoricalDefaults = (
  plans: OptimizerPlan[],
  currentPlanId: string | undefined
): { symbol: string; startDate: string; endDate: string } | null => {
  if (!plans.length) {
    return null;
  }
  const latest = plans.reduce<OptimizerPlan | null>((previous, candidate) => {
    if (currentPlanId && candidate.id === currentPlanId) {
      return previous;
    }
    if (!previous) {
      return candidate;
    }
    const previousTime = new Date(previous.updatedAt ?? previous.createdAt).getTime();
    const candidateTime = new Date(candidate.updatedAt ?? candidate.createdAt).getTime();
    return candidateTime > previousTime ? candidate : previous;
  }, null);
  if (!latest) {
    return null;
  }
  return {
    symbol: latest.symbol ?? '',
    startDate: formatDateInput(latest.startDate),
    endDate: formatDateInput(latest.endDate)
  };
};

function OptimizerPlanForm({ plan, submitting, submitLabel = '保存', error, onSubmit, onCancel }: OptimizerPlanFormProps) {
  const token = useAppSelector((state) => state.auth.token);
  const plans = useAppSelector((state) => state.optimizerPlans.plans);

  const historicalDefaults = useMemo(() => resolveHistoricalDefaults(plans, plan?.id), [plans, plan?.id]);

  const [metadata, setMetadata] = useState<OptimizerMetadata>({
    algorithms: [],
    baseMetrics: [],
    featureMetrics: [],
    defaults: {}
  });
  const [metadataStatus, setMetadataStatus] = useState<'idle' | 'loading' | 'succeeded' | 'failed'>('idle');
  const [metadataError, setMetadataError] = useState<string | null>(null);

  const [name, setName] = useState(plan?.name ?? '');
  const [strategy, setStrategy] = useState(plan?.strategy ?? '');
  const [symbol, setSymbol] = useState(plan?.symbol ?? historicalDefaults?.symbol ?? '');
  const [algorithm, setAlgorithm] = useState(plan?.algorithm ?? '');
  const planStartDate = formatDateInput(plan?.startDate);
  const planEndDate = formatDateInput(plan?.endDate);
  const defaultDateRange = useMemo(
    () => (!plan && !historicalDefaults ? resolveDefaultDateRange() : null),
    [historicalDefaults, plan]
  );

  type DateSource = 'plan' | 'historical' | 'default' | 'user' | 'api' | 'unknown';

  const [startDateState, setStartDateState] = useState<{ value: string; source: DateSource }>(() => {
    if (planStartDate) {
      return { value: planStartDate, source: 'plan' };
    }
    if (historicalDefaults?.startDate) {
      return { value: historicalDefaults.startDate, source: 'historical' };
    }
    if (defaultDateRange?.startDate) {
      return { value: defaultDateRange.startDate, source: 'default' };
    }
    return { value: '', source: 'unknown' };
  });

  const [endDateState, setEndDateState] = useState<{ value: string; source: DateSource }>(() => {
    if (planEndDate) {
      return { value: planEndDate, source: 'plan' };
    }
    if (historicalDefaults?.endDate) {
      return { value: historicalDefaults.endDate, source: 'historical' };
    }
    if (defaultDateRange?.endDate) {
      return { value: defaultDateRange.endDate, source: 'default' };
    }
    return { value: '', source: 'unknown' };
  });

  const startDate = startDateState.value;
  const endDate = endDateState.value;
  const [frequencyMinutes, setFrequencyMinutes] = useState(() => {
    if (plan?.frequencyMinutes != null) {
      return String(plan.frequencyMinutes);
    }
    return String(DEFAULT_FREQUENCY_MINUTES);
  });
  const [frequencyMinutesEdited, setFrequencyMinutesEdited] = useState(
    Boolean(plan?.frequencyMinutes != null)
  );
  const [iterations, setIterations] = useState(plan?.iterations != null ? String(plan.iterations) : '');
  const [selectedBaseMetrics, setSelectedBaseMetrics] = useState<string[]>(plan?.baseMetrics ?? []);
  const [selectedFeatureMetrics, setSelectedFeatureMetrics] = useState<string[]>(plan?.featureMetrics ?? []);
  const [baseParametersText, setBaseParametersText] = useState(() =>
    stringify(plan ? { ...clone(DEFAULT_BASE_PARAMETER_TEMPLATE), ...plan.parameters.base } : clone(DEFAULT_BASE_PARAMETER_TEMPLATE))
  );
  const [featureParametersText, setFeatureParametersText] = useState(() => stringify(plan?.parameters.features ?? {}));
  const [baseEdited, setBaseEdited] = useState(Boolean(plan));
  const [featureEdited, setFeatureEdited] = useState(Boolean(plan));
  const [localError, setLocalError] = useState<string | null>(null);
  const [dataRangeStatus, setDataRangeStatus] = useState<'idle' | 'loading'>('idle');
  const [dataRangeError, setDataRangeError] = useState<string | null>(null);

  const [domCoverage, setDomCoverage] = useState<OptimizerDomCoverageEntry[] | null>(null);
  const [domCoverageStatus, setDomCoverageStatus] = useState<'idle' | 'loading' | 'succeeded' | 'failed'>(
    'idle'
  );
  const [domCoverageError, setDomCoverageError] = useState<string | null>(null);
  const domCoverageCacheRef = useRef<Map<string, OptimizerDomCoverageEntry[]>>(new Map());
  const [rangeConfirmedAt, setRangeConfirmedAt] = useState<number | null>(() => (plan ? Date.now() : null));
  const lastConfirmedSymbolRef = useRef<string | null>(plan?.symbol ? plan.symbol.toUpperCase() : null);

  const lastFetchedSymbolRef = useRef<string | null>(null);
  const autoSelectDefaultsRef = useRef(false);

  const loadDomCoverage = useCallback(
    async (targetSymbol: string, options?: { force?: boolean }) => {
      const trimmed = targetSymbol.trim().toUpperCase();
      if (!trimmed) {
        setDomCoverage(null);
        setDomCoverageStatus('idle');
        setDomCoverageError(null);
        return null;
      }
      if (!token) {
        setDomCoverageStatus('failed');
        setDomCoverageError('登录后可获取 DOM 覆盖数据。');
        return null;
      }
      if (!options?.force) {
        const cached = domCoverageCacheRef.current.get(trimmed);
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
        const response = await fetchOptimizerDomCoverage(token, trimmed, 1);
        domCoverageCacheRef.current.set(trimmed, response);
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

  const handleConfirmRange = useCallback(
    (options?: { force?: boolean }) => {
      const trimmed = symbol.trim().toUpperCase();
      if (!trimmed) {
        setDomCoverageStatus('failed');
        setDomCoverageError('请先输入标的符号。');
        return;
      }
      if (!token) {
        setDomCoverageStatus('failed');
        setDomCoverageError('登录后可获取 DOM 覆盖数据。');
        return;
      }
      setRangeConfirmedAt(Date.now());
      lastConfirmedSymbolRef.current = trimmed;
      void loadDomCoverage(trimmed, { force: options?.force });
    },
    [loadDomCoverage, symbol, token]
  );

  useEffect(() => {
    if (!token) {
      setMetadata({ algorithms: [], baseMetrics: [], featureMetrics: [], defaults: {} });
      setMetadataStatus('idle');
      setMetadataError(null);
      return;
    }

    let active = true;

    setMetadataStatus('loading');
    setMetadataError(null);

    fetchOptimizerMetadata(token)
      .then((response) => {
        if (!active) {
          return;
        }
        setMetadata(response);
        setMetadataStatus('succeeded');
      })
      .catch((fetchError: unknown) => {
        if (!active) {
          return;
        }
        setMetadataStatus('failed');
        setMetadataError(
          fetchError instanceof Error ? fetchError.message : '加载优化器元数据失败，请稍后重试。'
        );
      });

    return () => {
      active = false;
    };
  }, [token]);

  useEffect(() => {
    if (!plan) {
      setRangeConfirmedAt(null);
      lastConfirmedSymbolRef.current = null;
      setDomCoverage(null);
      setDomCoverageStatus('idle');
      setDomCoverageError(null);
      setFrequencyMinutes(String(DEFAULT_FREQUENCY_MINUTES));
      setFrequencyMinutesEdited(false);
      return;
    }
    setName(plan.name ?? '');
    setStrategy(plan.strategy ?? '');
    setSymbol(plan.symbol ?? '');
    setAlgorithm(plan.algorithm ?? '');
    setStartDateState({ value: formatDateInput(plan.startDate), source: plan.startDate ? 'plan' : 'unknown' });
    setEndDateState({ value: formatDateInput(plan.endDate), source: plan.endDate ? 'plan' : 'unknown' });
    if (plan.frequencyMinutes != null) {
      setFrequencyMinutes(String(plan.frequencyMinutes));
      setFrequencyMinutesEdited(true);
    } else {
      setFrequencyMinutes(String(DEFAULT_FREQUENCY_MINUTES));
      setFrequencyMinutesEdited(false);
    }
    setIterations(plan.iterations != null ? String(plan.iterations) : '');
    setSelectedBaseMetrics(plan.baseMetrics ?? []);
    setSelectedFeatureMetrics(plan.featureMetrics ?? []);
    setBaseParametersText(
      stringify({ ...clone(DEFAULT_BASE_PARAMETER_TEMPLATE), ...plan.parameters.base })
    );
    setFeatureParametersText(stringify(plan.parameters.features ?? {}));
    setBaseEdited(true);
    setFeatureEdited(true);
    if (plan.symbol && token) {
      const normalizedSymbol = plan.symbol.toUpperCase();
      lastConfirmedSymbolRef.current = normalizedSymbol;
      setRangeConfirmedAt(Date.now());
      void loadDomCoverage(normalizedSymbol);
    }
  }, [
    loadDomCoverage,
    plan?.algorithm,
    plan?.baseMetrics,
    plan?.endDate,
    plan?.featureMetrics,
    plan?.frequencyMinutes,
    plan?.id,
    plan?.iterations,
    plan?.name,
    plan?.parameters,
    plan?.startDate,
    plan?.strategy,
    plan?.symbol,
    token
  ]);

  useEffect(() => {
    if (plan) {
      return;
    }
    if (historicalDefaults) {
      setSymbol((previous) => previous || historicalDefaults.symbol || '');
      if ((!startDate && historicalDefaults.startDate) || startDateState.source === 'default') {
        setStartDateState({ value: historicalDefaults.startDate, source: 'historical' });
      }
      if ((!endDate && historicalDefaults.endDate) || endDateState.source === 'default') {
        setEndDateState({ value: historicalDefaults.endDate, source: 'historical' });
      }
    }
  }, [endDate, endDateState.source, historicalDefaults, plan, startDate, startDateState.source]);

  useEffect(() => {
    if (algorithm || metadata.algorithms.length === 0) {
      return;
    }
    setAlgorithm(metadata.algorithms[0]);
  }, [algorithm, metadata.algorithms]);

  useEffect(() => {
    if (plan) {
      return;
    }
    if (frequencyMinutesEdited) {
      return;
    }
    const metadataFrequency = metadata.defaults.frequency_minutes;
    const resolved =
      typeof metadataFrequency === 'number' && Number.isFinite(metadataFrequency)
        ? metadataFrequency
        : DEFAULT_FREQUENCY_MINUTES;
    const next = String(resolved);
    if (frequencyMinutes !== next) {
      setFrequencyMinutes(next);
    }
  }, [frequencyMinutes, frequencyMinutesEdited, metadata.defaults, plan]);

  useEffect(() => {
    if (plan) {
      autoSelectDefaultsRef.current = true;
      return;
    }
    if (autoSelectDefaultsRef.current) {
      return;
    }
    if (metadataStatus !== 'succeeded') {
      return;
    }
    const baseFromMetadata = metadata.baseMetrics ?? [];
    const featureFromMetadata = metadata.featureMetrics ?? [];
    if (selectedBaseMetrics.length === 0 && baseFromMetadata.length > 0) {
      setSelectedBaseMetrics(baseFromMetadata);
    }
    if (selectedFeatureMetrics.length === 0 && featureFromMetadata.length > 0) {
      setSelectedFeatureMetrics(featureFromMetadata);
    }
    autoSelectDefaultsRef.current = true;
  }, [
    metadata.baseMetrics,
    metadata.featureMetrics,
    metadataStatus,
    plan,
    selectedBaseMetrics.length,
    selectedFeatureMetrics.length
  ]);

  useEffect(() => {
    const templates = buildParameterTemplates(selectedBaseMetrics, selectedFeatureMetrics);
    if (!baseEdited) {
      setBaseParametersText(stringify(templates.base));
    }
    setFeatureParametersText((previous) => {
      const current = safeParseFeatureObject(previous);
      const merged = featureEdited
        ? mergeFeatureTemplates(selectedFeatureMetrics, current, templates.features)
        : templates.features;
      return stringify(merged);
    });
  }, [baseEdited, featureEdited, selectedBaseMetrics, selectedFeatureMetrics]);

  const fetchDataRange = useCallback(
    async (allowRepeat = false) => {
      if (!token) {
        return;
      }
      const trimmed = symbol.trim();
      if (!trimmed || trimmed.length < 2) {
        return;
      }
      if (!allowRepeat && lastFetchedSymbolRef.current === trimmed) {
        return;
      }
      setDataRangeStatus('loading');
      setDataRangeError(null);
      try {
        const response = await fetchOptimizerPlanDataRange(token, trimmed);
        lastFetchedSymbolRef.current = trimmed;
        if (response) {
          const normalizedStart = formatDateInput(response.startDate);
          const normalizedEnd = formatDateInput(response.endDate);
          if (normalizedStart && (!startDate || startDateState.source === 'default')) {
            setStartDateState({ value: normalizedStart, source: 'api' });
          }
          if (normalizedEnd && (!endDate || endDateState.source === 'default')) {
            setEndDateState({ value: normalizedEnd, source: 'api' });
          }
        }
      } catch (rangeError) {
        lastFetchedSymbolRef.current = allowRepeat ? null : lastFetchedSymbolRef.current;
        setDataRangeError(
          rangeError instanceof Error ? rangeError.message : '无法获取数据范围，请稍后重试。'
        );
      } finally {
        setDataRangeStatus('idle');
      }
    },
    [endDate, endDateState.source, startDate, startDateState.source, symbol, token]
  );

  useEffect(() => {
    if (!plan && symbol) {
      void fetchDataRange(false);
    }
  }, [fetchDataRange, plan, symbol]);

  const handleBaseMetricToggle = (metric: string) => {
    setSelectedBaseMetrics((previous) =>
      previous.includes(metric) ? previous.filter((item) => item !== metric) : [...previous, metric]
    );
  };

  const handleFeatureMetricToggle = (metric: string) => {
    setSelectedFeatureMetrics((previous) =>
      previous.includes(metric) ? previous.filter((item) => item !== metric) : [...previous, metric]
    );
  };

  const handleFrequencyMinutesChange = (value: string) => {
    setFrequencyMinutes(value);
    setFrequencyMinutesEdited(true);
  };

  const handleSymbolChange = (value: string) => {
    const next = value.toUpperCase();
    setSymbol(next);
    const trimmed = next.trim();
    if (lastConfirmedSymbolRef.current && trimmed !== lastConfirmedSymbolRef.current) {
      lastConfirmedSymbolRef.current = null;
      setRangeConfirmedAt(null);
      setDomCoverage(null);
      setDomCoverageStatus('idle');
      setDomCoverageError(null);
    }
  };

  const handleParameterPaste = useCallback(
    (event: React.ClipboardEvent<HTMLTextAreaElement>) => {
      const text = getTrustedClipboardText(event);
      if (!text) {
        return;
      }
      let parsed: unknown;
      try {
        parsed = JSON.parse(text);
      } catch (parseError) {
        return;
      }
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        return;
      }
      const record = parsed as Record<string, unknown>;
      const parametersSource =
        record.parameters && typeof record.parameters === 'object' && !Array.isArray(record.parameters)
          ? (record.parameters as Record<string, unknown>)
          : record;
      let prevented = false;

      const baseCandidate = parametersSource.base;
      if (baseCandidate && typeof baseCandidate === 'object' && !Array.isArray(baseCandidate)) {
        if (!prevented) {
          event.preventDefault();
          prevented = true;
        }
        setBaseParametersText(stringify(baseCandidate as Record<string, unknown>));
        setBaseEdited(true);
      }

      const featureCandidate = parametersSource.features;
      if (featureCandidate && typeof featureCandidate === 'object' && !Array.isArray(featureCandidate)) {
        if (!prevented) {
          event.preventDefault();
          prevented = true;
        }
        const normalizedFeatures = safeParseFeatureObject(JSON.stringify(featureCandidate));
        setFeatureParametersText(stringify(normalizedFeatures));
        setFeatureEdited(true);
        const metricsFromPaste = Object.keys(normalizedFeatures);
        if (metricsFromPaste.length) {
          setSelectedFeatureMetrics((previous) => mergeMetricOptions(previous, metricsFromPaste));
        }
      }

      const baseMetricsCandidate = record['base_metrics'] ?? record['baseMetrics'];
      const featureMetricsCandidate = record['feature_metrics'] ?? record['featureMetrics'];
      if (Array.isArray(baseMetricsCandidate)) {
        setSelectedBaseMetrics(normalizeSelection(baseMetricsCandidate));
      }
      if (Array.isArray(featureMetricsCandidate)) {
        setSelectedFeatureMetrics(normalizeSelection(featureMetricsCandidate));
      }
      if (typeof record['algorithm'] === 'string') {
        setAlgorithm(record['algorithm']);
      }
      if (typeof record['strategy'] === 'string') {
        setStrategy(record['strategy']);
      }
      if (typeof record['symbol'] === 'string') {
        setSymbol(record['symbol'].toUpperCase());
      }
    },
    []
  );

  const handleSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setLocalError(null);
    try {
      if (!name.trim()) {
        throw new Error('请输入计划名称');
      }
      if (!symbol.trim()) {
        throw new Error('请输入标的符号');
      }
      if (!algorithm.trim()) {
        throw new Error('请选择优化算法');
      }
      const baseParameters = parseBaseParameters(baseParametersText);
      const featureParameters = parseFeatureParameters(featureParametersText);
      const trimmedStrategy = strategy.trim();
      const payload: OptimizerPlanMutationParams = {
        name: name.trim(),
        symbol: symbol.trim().toUpperCase(),
        algorithm: algorithm.trim(),
        baseMetrics: selectedBaseMetrics,
        featureMetrics: selectedFeatureMetrics,
        startDate: startDate ? formatDateInput(startDate) : null,
        endDate: endDate ? formatDateInput(endDate) : null,
        frequencyMinutes: frequencyMinutes ? Number.parseInt(frequencyMinutes, 10) || null : null,
        iterations: iterations ? Number.parseInt(iterations, 10) || null : null,
        parameters: {
          base: baseParameters,
          features: featureParameters
        }
      };
      if (trimmedStrategy) {
        payload.strategy = trimmedStrategy;
      }
      await onSubmit(payload);
    } catch (submitError) {
      setLocalError(submitError instanceof Error ? submitError.message : '提交优化计划失败，请稍后重试。');
    }
  };

  const resolvedBaseMetrics = mergeMetricOptions(metadata.baseMetrics, selectedBaseMetrics);
  const resolvedFeatureMetrics = mergeMetricOptions(metadata.featureMetrics, selectedFeatureMetrics);

  const stats = useMemo(() => {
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

    const baseMetricCount = selectedBaseMetrics.length;
    const featureMetricCount = selectedFeatureMetrics.length;
    const totalMetricCount = baseMetricCount + featureMetricCount;

    const baseAnalysis = analyzeBaseParameterText(baseParametersText);
    const featureAnalysis = analyzeFeatureParameterText(featureParametersText);
    const parameterLengths = [...baseAnalysis.lengths, ...featureAnalysis.lengths];
    const parameterDimension = baseAnalysis.dimension + featureAnalysis.dimension;
    const combinationCount = parameterLengths.length
      ? parameterLengths.reduce<bigint>((accumulator, value) => accumulator * BigInt(value), 1n)
      : null;

    const hasConfirmedSymbol =
      rangeConfirmedAt !== null && trimmedSymbol && lastConfirmedSymbolRef.current === trimmedSymbol;
    let samples: number | null = null;
    let overlapRatio: number | null = null;
    if (hasConfirmedSymbol && range) {
      const sampleResult = computeSamplesInRange(domCoverage, range);
      samples = sampleResult.samples;
      overlapRatio = sampleResult.overlapRatio;
    }

    const rangeDays = range ? Math.round(range.durationMs / DAY_IN_MS) : null;

    const statusMessages: Array<{ type: 'info' | 'warning' | 'error'; text: string }> = [];
    if (!trimmedSymbol) {
      statusMessages.push({ type: 'info', text: '请输入标的后点击“计算统计”。' });
    }
    if (!token) {
      statusMessages.push({ type: 'info', text: '登录后可获取 DOM 覆盖数据。' });
    }
    if (!range) {
      statusMessages.push({ type: 'info', text: '请填写有效的开始/结束日期以估算样本量。' });
    }
    if (!hasConfirmedSymbol && trimmedSymbol) {
      statusMessages.push({ type: 'info', text: '尚未确认区间，点击“计算统计”以刷新统计。' });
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
  }, [
    baseParametersText,
    domCoverage,
    domCoverageError,
    domCoverageStatus,
    endDate,
    featureParametersText,
    rangeConfirmedAt,
    selectedBaseMetrics,
    selectedFeatureMetrics,
    startDate,
    symbol,
    token
  ]);

  return (
    <form className={styles.form} onSubmit={handleSubmit}>
      <section className={styles.section}>
        <h3 className={styles.sectionTitle}>基础信息</h3>
        <div className={styles.fieldGrid}>
          <label className={styles.field}>
            <span>计划名称</span>
            <input value={name} onChange={(event) => setName(event.target.value)} placeholder="例如：每周再训练" required />
          </label>
          <label className={styles.field}>
            <span>策略 ID</span>
            <input value={strategy} onChange={(event) => setStrategy(event.target.value)} placeholder="strategy-id" />
          </label>
          <label className={styles.field}>
            <span>标的</span>
            <input
              value={symbol}
              onChange={(event) => handleSymbolChange(event.target.value)}
              onBlur={() => fetchDataRange(true)}
              placeholder="ESM4"
              required
            />
          </label>
          <label className={styles.field}>
            <span>算法</span>
            <select value={algorithm} onChange={(event) => setAlgorithm(event.target.value)} required>
              {metadata.algorithms.length === 0 ? <option value="">加载中...</option> : null}
              {metadata.algorithms.map((item) => (
                <option key={item} value={item}>
                  {item}
                </option>
              ))}
              {algorithm && !metadata.algorithms.includes(algorithm) ? (
                <option value={algorithm}>{algorithm}</option>
              ) : null}
            </select>
          </label>
          <label className={styles.field}>
            <span>开始日期</span>
            <input
              value={startDate}
              onChange={(event) => {
                setStartDateState({ value: event.target.value, source: 'user' });
                setRangeConfirmedAt(null);
              }}
              placeholder="2024-06-01"
            />
          </label>
          <label className={styles.field}>
            <span>结束日期</span>
            <input
              value={endDate}
              onChange={(event) => {
                setEndDateState({ value: event.target.value, source: 'user' });
                setRangeConfirmedAt(null);
              }}
              placeholder="2024-06-30"
            />
          </label>
          <label className={styles.field}>
            <span>执行频率（分钟）</span>
            <input
              value={frequencyMinutes}
              onChange={(event) => handleFrequencyMinutesChange(event.target.value)}
              placeholder="60"
              inputMode="numeric"
            />
          </label>
          <label className={styles.field}>
            <span>迭代次数</span>
            <input
              value={iterations}
              onChange={(event) => setIterations(event.target.value)}
              placeholder="200"
              inputMode="numeric"
            />
          </label>
        </div>
        {dataRangeStatus === 'loading' ? (
          <p className={styles.helperText}>正在获取标的数据范围...</p>
        ) : null}
        {dataRangeError ? <p className={styles.helperTextError}>{dataRangeError}</p> : null}
      </section>

      <section className={styles.section}>
        <div className={styles.sectionHeader}>
          <h3 className={styles.sectionTitle}>区间统计</h3>
          <div className={styles.sectionActions}>
            <button
              type="button"
              className={styles.inlineButton}
              onClick={() => handleConfirmRange()}
              disabled={domCoverageStatus === 'loading'}
            >
              {rangeConfirmedAt ? '重新计算' : '计算统计'}
            </button>
            <button
              type="button"
              className={styles.inlineGhostButton}
              onClick={() => handleConfirmRange({ force: true })}
              disabled={domCoverageStatus === 'loading'}
            >
              刷新覆盖
            </button>
          </div>
        </div>
        <div className={styles.statsGrid}>
          <div className={styles.statsItem}>
            <span className={styles.statsLabel}>区间长度</span>
            <span className={styles.statsValue}>
              {stats.rangeDays !== null ? `${formatNumber(stats.rangeDays)} 天` : '--'}
            </span>
            <span className={styles.statsHint}>
              {startDate && endDate ? `${startDate || '--'} ~ ${endDate || '--'}` : '等待有效日期'}
            </span>
          </div>
          <div className={styles.statsItem}>
            <span className={styles.statsLabel}>样本量预估</span>
            <span className={styles.statsValue}>
              {stats.samples !== null ? formatNumber(stats.samples) : '--'}
            </span>
            <span className={styles.statsHint}>
              {stats.overlapRatio !== null
                ? `覆盖率 ${(stats.overlapRatio * 100).toFixed(1)}%`
                : '等待 DOM 覆盖结果'}
            </span>
          </div>
          <div className={styles.statsItem}>
            <span className={styles.statsLabel}>指标数量</span>
            <span className={styles.statsValue}>{formatNumber(stats.totalMetricCount)}</span>
            <span className={styles.statsHint}>
              基础 {formatNumber(stats.baseMetricCount)} / 特征 {formatNumber(stats.featureMetricCount)}
            </span>
          </div>
          <div className={styles.statsItem}>
            <span className={styles.statsLabel}>参数组合</span>
            <span className={styles.statsValue}>
              {stats.combinationCount !== null ? formatBigInt(stats.combinationCount) : '--'}
            </span>
            <span className={styles.statsHint}>
              {stats.parameterDimension > 0
                ? `参数维度 ${formatNumber(stats.parameterDimension)}`
                : '等待有效参数 JSON'}
            </span>
          </div>
        </div>
        {stats.statusMessages.length ? (
          <div className={styles.statusList}>
            {stats.statusMessages.map((message, index) => (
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
        <div className={styles.sectionHeader}>
          <h3 className={styles.sectionTitle}>指标选择</h3>
          {metadataStatus === 'loading' ? <span className={styles.helperText}>元数据加载中...</span> : null}
          {metadataError ? <span className={styles.helperTextError}>{metadataError}</span> : null}
        </div>
        <div className={styles.metricGroups}>
          <div className={styles.metricColumn}>
            <h4 className={styles.metricTitle}>基础指标</h4>
            <div className={styles.metricList}>
              {resolvedBaseMetrics.length === 0 ? (
                <span className={styles.helperText}>暂无可用基础指标。</span>
              ) : (
                resolvedBaseMetrics.map((metric) => (
                  <label key={metric} className={styles.checkboxLabel}>
                    <input
                      type="checkbox"
                      checked={selectedBaseMetrics.includes(metric)}
                      onChange={() => handleBaseMetricToggle(metric)}
                    />
                    <span>{METRIC_LABELS[metric] ?? metric}</span>
                  </label>
                ))
              )}
            </div>
          </div>
          <div className={styles.metricColumn}>
            <h4 className={styles.metricTitle}>特征指标</h4>
            <div className={styles.metricList}>
              {resolvedFeatureMetrics.length === 0 ? (
                <span className={styles.helperText}>暂无可用特征指标。</span>
              ) : (
                resolvedFeatureMetrics.map((metric) => (
                  <label key={metric} className={styles.checkboxLabel}>
                    <input
                      type="checkbox"
                      checked={selectedFeatureMetrics.includes(metric)}
                      onChange={() => handleFeatureMetricToggle(metric)}
                    />
                    <span>{METRIC_LABELS[metric] ?? metric}</span>
                  </label>
                ))
              )}
            </div>
          </div>
        </div>
      </section>

      <section className={styles.section}>
        <h3 className={styles.sectionTitle}>参数配置</h3>
        <div className={styles.parameterGrid}>
          <label className={styles.field}>
            <span>基础参数 JSON</span>
            <textarea
              className={styles.textarea}
              rows={8}
              value={baseParametersText}
              onChange={(event) => {
                setBaseParametersText(event.target.value);
                setBaseEdited(true);
              }}
              onPaste={handleParameterPaste}
              spellCheck={false}
            />
          </label>
          <label className={styles.field}>
            <span>特征参数 JSON</span>
            <textarea
              className={styles.textarea}
              rows={8}
              value={featureParametersText}
              onChange={(event) => {
                setFeatureParametersText(event.target.value);
                setFeatureEdited(true);
              }}
              onPaste={handleParameterPaste}
              spellCheck={false}
            />
          </label>
        </div>
        <p className={styles.helperText}>
          支持手动粘贴完整计划 JSON，系统会自动拆分至对应字段（仅限用户触发的粘贴）。
        </p>
      </section>

      {localError ? <div className={styles.error}>{localError}</div> : null}
      {error ? <div className={styles.error}>{error}</div> : null}

      <div className={styles.actions}>
        {onCancel ? (
          <button type="button" className={styles.secondaryButton} onClick={onCancel}>
            取消
          </button>
        ) : null}
        <button type="submit" className={styles.primaryButton} disabled={submitting}>
          {submitting ? '提交中...' : submitLabel}
        </button>
      </div>
    </form>
  );
}

export default OptimizerPlanForm;
