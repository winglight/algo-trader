import { FormEvent, useCallback, useEffect, useMemo, useState } from 'react';
import { PanelCard, Heading, Text } from '@ui-kit';
import clsx from 'clsx';
import { modelOpsClient } from '../../../services/api/client';
import styles from './DatasetWorkbench.module.css';

type FeatureMode = 'tabular' | 'patch' | 'lob' | 'multimodal';
type LabelType = 'regression' | 'classification' | 'strategy';
type CompatibilityStatus = 'pending' | 'pass' | 'warn' | 'fail';

interface FeatureField {
  name: string;
  type: string;
  required?: boolean;
  missingRatio?: number;
}

interface FeatureTypeExpectation {
  name: string;
  expectedType: string;
  actualType: string;
}

interface FeatureDiffSummary {
  missingRequired: string[];
  missingRecommended: string[];
  typeMismatches: FeatureTypeExpectation[];
  highMissingRatio: string[];
}

interface CompatibilityIssue {
  severity: 'error' | 'warning';
  code: string;
  message: string;
}

interface CompatibilitySnapshot {
  status: CompatibilityStatus;
  timestamp: string;
  summary: string;
  issues: CompatibilityIssue[];
  converterId: string | null;
}

interface DatasetCompatibility {
  status: CompatibilityStatus;
  checkedAt: string | null;
  summary: string;
  issues: CompatibilityIssue[];
  history: CompatibilitySnapshot[];
  featureDiff: FeatureDiffSummary;
}

interface ConverterOption {
  id: string;
  label: string;
  description?: string;
  supportedModes: FeatureMode[];
  supportsMinuteGranularity: boolean;
  allowedFamilies?: string[];
}

interface DatasetRecord {
  id: string;
  name: string;
  symbol: string;
  timeframe: string;
  sequenceLength: number;
  featureMode: FeatureMode;
  labelType: LabelType;
  converterId: string | null;
  converters: ConverterOption[];
  schema: FeatureField[];
  multiscaleBuckets?: string[];
  startAt?: string;
  endAt?: string;
  split?: string;
  lookback?: number;
  synthetic?: boolean;
  compatibility?: Partial<DatasetCompatibility>;
}

interface DatasetRegistryResponse {
  datasets: DatasetRecord[];
}

interface CurrentModelInfo {
  key: string;
  displayName: string;
  version: string;
  family: string;
  requiredTimeframe: string;
  minSequenceLength: number;
  featureModes: FeatureMode[];
  labelType: LabelType;
  preferredConverter: string;
  allowedConverters: string[];
  requiredFeatures: string[];
  recommendedFeatures?: string[];
  expectedFeatureTypes?: Record<string, string>;
  missingValueTolerance?: number;
  requiresMultiscaleBuckets?: boolean;
  notes?: string;
}

interface CurrentModelResponse {
  currentModel: CurrentModelInfo;
}

interface ActivationOverview {
  model_name?: string;
  version?: string;
  activated_at?: string | null;
}

interface ApiModelCompatibility {
  timeframes?: string[];
  min_sequence_length?: number;
  feature_modes?: string[];
  label_types?: string[];
  supported_converters?: string[];
  notes?: string | null;
}

interface ApiModelLatestTraining {
  version?: string;
}

interface ApiCatalogModel {
  key?: string;
  display_name?: string;
  family?: string;
  granularity?: string;
  default_converter?: string | null;
  compatibility?: ApiModelCompatibility | null;
  latest_training?: ApiModelLatestTraining | null;
  registry_model_name?: string | null;
}

interface ApiDatasetConverter {
  id?: string;
  label?: string;
  description?: string | null;
  output_granularity?: string | null;
  supported_granularities?: string[];
  allowed_families?: string[];
}

interface ModelCatalogResponse {
  models?: ApiCatalogModel[];
  converters?: ApiDatasetConverter[];
  total?: number;
}

// Cached dataset split response from backend
interface CachedDatasetSplit {
  id: string;
  symbol: string;
  interval: string;
  split: string;
  lookback: number;
  synthetic: boolean;
  lookbackWindow: string;
  createdAt: string;
  rows: number;
  featureCount: number;
  startAt?: string;
  endAt?: string;
  features?: string[];
}

interface CachedDatasetSplitResponse {
  splits: CachedDatasetSplit[];
  syntheticEnabled?: boolean;
  defaults?: {
    cachePath: string;
    defaultSymbol: string;
    defaultInterval: string;
    sequenceLength: number;
  } | null;
}

interface DatasetFeatureStatistic {
  feature: string;
  mean?: number;
  std?: number;
  min?: number;
  max?: number;
  missingRatio?: number;
}

interface DatasetSplitFeatureResponse {
  split: string;
  symbol?: string;
  interval?: string;
  lookback?: number;
  synthetic?: boolean;
  statistics: DatasetFeatureStatistic[];
  warnings?: string[];
}

interface DatasetSplitFormState {
  symbol: string;
  intervals: string[];
  lookback: number;
  synthetic: boolean;
  split: string;
  startAt: string;
  endAt: string;
}

interface DatasetRow extends DatasetRecord {
  compatibility: DatasetCompatibility;
}

interface CompatibilityEvaluation {
  status: CompatibilityStatus;
  summary: string;
  issues: CompatibilityIssue[];
  featureDiff: FeatureDiffSummary;
  timestamp: string;
}

const TIMEFRAME_ORDER = ['1m', '5m', '15m', '30m', '1h', '4h', '1d'];
const TARGET_DATASET_SPLIT = 'train';
const DEFAULT_FEATURE_MODES: FeatureMode[] = ['tabular', 'patch', 'lob', 'multimodal'];

function composeDatasetName({
  symbol,
  interval,
  split,
  lookbackWindow,
  synthetic
}: {
  symbol: string;
  interval: string;
  split?: string;
  lookbackWindow?: string;
  synthetic?: boolean;
}) {
  const parts = [symbol, interval];
  if (split) {
    parts.push(split.toUpperCase());
  }
  if (lookbackWindow) {
    parts.push(lookbackWindow);
  }
  const base = parts.filter(Boolean).join(' • ');
  return synthetic ? `${base}（合成增强）` : base;
}

function normaliseDataset(record: DatasetRecord): DatasetRow {
  const baseDiff: FeatureDiffSummary = {
    missingRequired: [],
    missingRecommended: [],
    typeMismatches: [],
    highMissingRatio: []
  };

  const defaultCompatibility: DatasetCompatibility = {
    status: record.compatibility?.status ?? 'pending',
    checkedAt: record.compatibility?.checkedAt ?? null,
    summary:
      record.compatibility?.summary ??
      '尚未运行兼容性校验。',
    issues: record.compatibility?.issues ?? [],
    history: record.compatibility?.history ?? [],
    featureDiff: record.compatibility?.featureDiff ?? baseDiff
  };

  return {
    ...record,
    compatibility: {
      ...defaultCompatibility,
      featureDiff: {
        ...baseDiff,
        ...defaultCompatibility.featureDiff
      }
    }
  };
}

function formatFeatureMode(mode: FeatureMode) {
  switch (mode) {
    case 'patch':
      return '补丁 Tensor';
    case 'lob':
      return 'LOB 张量';
    case 'multimodal':
      return '多模态融合';
    default:
      return '表格特征';
  }
}

function normaliseFeatureMode(value: string | undefined | null): FeatureMode {
  const lower = value?.toLowerCase() ?? '';
  if (lower.includes('patch')) {
    return 'patch';
  }
  if (lower.includes('lob') || lower.includes('orderbook')) {
    return 'lob';
  }
  if (lower.includes('multi')) {
    return 'multimodal';
  }
  return 'tabular';
}

function supportsMinuteGranularity(granularity: string) {
  const lower = granularity.toLowerCase().trim();
  if (lower.endsWith('ms')) {
    return false;
  }
  return lower.endsWith('m');
}

function buildCurrentModel(
  activation: ActivationOverview | null,
  catalogModel: ApiCatalogModel | null
): CurrentModelInfo | null {
  if (!catalogModel) {
    return null;
  }
  const compatibility = catalogModel.compatibility ?? {};
  const compatModes = Array.isArray(compatibility.feature_modes)
    ? compatibility.feature_modes
    : [];
  const featureModes =
    compatModes.length > 0
      ? compatModes.map((mode) => normaliseFeatureMode(mode))
      : DEFAULT_FEATURE_MODES;
  const labelTypes = Array.isArray(compatibility.label_types)
    ? compatibility.label_types
    : [];
  const labelType = (labelTypes[0] as LabelType | undefined) ?? 'regression';
  const allowedConverters = Array.isArray(compatibility.supported_converters)
    ? compatibility.supported_converters
    : [];
  const preferredConverter =
    catalogModel.default_converter ??
    allowedConverters[0] ??
    '';
  const requiredTimeframe =
    catalogModel.granularity ??
    compatibility.timeframes?.[0] ??
    '1m';
  return {
    key: catalogModel.key ?? activation?.model_name ?? '',
    displayName: catalogModel.display_name ?? catalogModel.key ?? activation?.model_name ?? '—',
    version: activation?.version ?? catalogModel.latest_training?.version ?? '—',
    family: catalogModel.family ?? '—',
    requiredTimeframe,
    minSequenceLength: compatibility.min_sequence_length ?? 0,
    featureModes,
    labelType,
    preferredConverter,
    allowedConverters,
    requiredFeatures: [],
    recommendedFeatures: [],
    expectedFeatureTypes: undefined,
    missingValueTolerance: undefined,
    requiresMultiscaleBuckets: false,
    notes: compatibility.notes ?? undefined
  };
}

function buildConverterOptions(
  converters: ApiDatasetConverter[],
  currentModel: CurrentModelInfo | null
): ConverterOption[] {
  const fallbackModes = currentModel?.featureModes?.length ? currentModel.featureModes : DEFAULT_FEATURE_MODES;
  return converters
    .map<ConverterOption | null>((converter) => {
      const id = converter.id ?? '';
      if (!id) {
        return null;
      }
      const supportedGranularities = converter.supported_granularities ?? [];
      const supportsMinute = supportedGranularities.some((gran) => supportsMinuteGranularity(gran));
      const baseOption: ConverterOption = {
        id,
        label: converter.label ?? id,
        supportedModes: fallbackModes,
        supportsMinuteGranularity: supportsMinute,
        allowedFamilies: converter.allowed_families ?? undefined
      };
      if (converter.description) {
        return {
          ...baseOption,
          description: converter.description
        };
      }
      return baseOption;
    })
    .filter((entry): entry is ConverterOption => entry !== null);
}

function resolveActiveCatalogModel(
  models: ApiCatalogModel[],
  activation: ActivationOverview | null
) {
  if (!activation?.model_name) {
    return null;
  }
  const direct = models.find((model) => model.key === activation.model_name);
  if (direct) {
    return direct;
  }
  return models.find((model) => model.registry_model_name === activation.model_name) ?? null;
}

function statusLabel(status: CompatibilityStatus) {
  switch (status) {
    case 'pass':
      return '通过';
    case 'warn':
      return '警告';
    case 'fail':
      return '失败';
    default:
      return '待校验';
  }
}

function statusClass(status: CompatibilityStatus) {
  switch (status) {
    case 'pass':
      return styles.statusPass;
    case 'warn':
      return styles.statusWarn;
    case 'fail':
      return styles.statusFail;
    default:
      return styles.statusPending;
  }
}

function timeframeToMinutes(interval: string) {
  const match = interval.match(/^(\d+)([smhd])$/i);
  if (!match) {
    return null;
  }
  const value = Number.parseInt(match[1], 10);
  const unit = match[2].toLowerCase();
  const multiplier =
    unit === 's'
      ? 1 / 60
      : unit === 'm'
        ? 1
        : unit === 'h'
          ? 60
          : 60 * 24;
  return value * multiplier;
}

function compareTimeframe(datasetTimeframe: string, required: string) {
  const datasetIndex = TIMEFRAME_ORDER.indexOf(datasetTimeframe);
  const requiredIndex = TIMEFRAME_ORDER.indexOf(required);
  if (datasetIndex === -1 || requiredIndex === -1) {
    if (datasetTimeframe !== required) {
      return { severity: 'error' as const, message: `时间粒度 ${datasetTimeframe} 与模型要求 ${required} 不匹配。` };
    }
    return null;
  }

  if (datasetIndex === requiredIndex) {
    return null;
  }

  if (datasetIndex < requiredIndex) {
    return {
      severity: 'warning' as const,
      message: `数据集粒度 ${datasetTimeframe} 早于模型要求的 ${required}，将按需聚合。`
    };
  }

  return {
    severity: 'error' as const,
    message: `数据集粒度 ${datasetTimeframe} 低于模型需要的分钟级 ${required}，无法下采样。`
  };
}

function evaluateCompatibility(dataset: DatasetRow, model: CurrentModelInfo): CompatibilityEvaluation {
  const issues: CompatibilityIssue[] = [];
  const missingRequired: string[] = [];
  const missingRecommended: string[] = [];
  const typeMismatches: FeatureTypeExpectation[] = [];
  const highMissingRatio: string[] = [];

  const timeframeIssue = compareTimeframe(dataset.timeframe, model.requiredTimeframe);
  if (timeframeIssue) {
    issues.push({
      severity: timeframeIssue.severity,
      code: 'timeframe',
      message: timeframeIssue.message
    });
  }

  if (dataset.sequenceLength < model.minSequenceLength) {
    issues.push({
      severity: 'error',
      code: 'sequence_length',
      message: `序列长度 ${dataset.sequenceLength} 小于模型要求的 ${model.minSequenceLength}。`
    });
  }

  if (!model.featureModes.includes(dataset.featureMode)) {
    issues.push({
      severity: 'error',
      code: 'feature_mode',
      message: `当前模型要求 ${formatFeatureMode(model.featureModes[0])}，数据集为 ${formatFeatureMode(dataset.featureMode)}。`
    });
  }

  if (dataset.labelType !== model.labelType) {
    issues.push({
      severity: 'error',
      code: 'label_type',
      message: `标签类型 ${dataset.labelType} 与模型任务 ${model.labelType} 不一致。`
    });
  }

  if (dataset.converterId && !model.allowedConverters.includes(dataset.converterId)) {
    issues.push({
      severity: 'error',
      code: 'converter',
      message: `转换器 ${dataset.converterId} 未在模型允许列表中。`
    });
  }

  if (!dataset.converterId) {
    issues.push({
      severity: 'warning',
      code: 'converter_missing',
      message: '尚未选择默认转换器。'
    });
  }

  const datasetFields = new Map<string, FeatureField>();
  dataset.schema.forEach((field) => {
    datasetFields.set(field.name, field);
    if (
      typeof field.missingRatio === 'number' &&
      typeof model.missingValueTolerance === 'number' &&
      field.missingRatio > model.missingValueTolerance
    ) {
      highMissingRatio.push(field.name);
      issues.push({
        severity: 'warning',
        code: `missing_ratio:${field.name}`,
        message: `特征 ${field.name} 缺失率 ${(field.missingRatio * 100).toFixed(1)}% 超过阈值 ${(model.missingValueTolerance * 100).toFixed(1)}%。`
      });
    }
  });

  model.requiredFeatures.forEach((feature) => {
    const field = datasetFields.get(feature);
    if (!field) {
      missingRequired.push(feature);
      issues.push({
        severity: 'error',
        code: `feature_missing:${feature}`,
        message: `缺少必备特征 ${feature}。`
      });
      return;
    }
    const expectedType = model.expectedFeatureTypes?.[feature];
    if (expectedType && field.type && field.type !== expectedType) {
      typeMismatches.push({
        name: feature,
        expectedType,
        actualType: field.type
      });
      issues.push({
        severity: 'warning',
        code: `feature_type:${feature}`,
        message: `特征 ${feature} 类型 ${field.type} 与期望 ${expectedType} 不一致。`
      });
    }
  });

  model.recommendedFeatures?.forEach((feature) => {
    if (!datasetFields.has(feature)) {
      missingRecommended.push(feature);
      issues.push({
        severity: 'warning',
        code: `feature_recommended:${feature}`,
        message: `建议补充特征 ${feature} 以提升表现。`
      });
    }
  });

  if (model.requiresMultiscaleBuckets) {
    if (!dataset.multiscaleBuckets || dataset.multiscaleBuckets.length === 0) {
      issues.push({
        severity: 'error',
        code: 'multiscale_missing',
        message: '模型需要多分辨率输入，数据集缺少 multiscale_buckets。'
      });
    } else if (dataset.multiscaleBuckets.length < 3) {
      issues.push({
        severity: 'warning',
        code: 'multiscale_incomplete',
        message: '多分辨率桶数量不足，建议补齐日/周尺度。'
      });
    }
  }

  const hasError = issues.some((issue) => issue.severity === 'error');
  const warningCount = issues.filter((issue) => issue.severity === 'warning').length;

  let summary: string;
  if (hasError) {
    const firstError = issues.find((issue) => issue.severity === 'error');
    summary = firstError ? `阻断性错误：${firstError.message}` : '存在阻断性错误。';
  } else if (warningCount > 0) {
    const firstWarning = issues.find((issue) => issue.severity === 'warning');
    summary = `存在 ${warningCount} 个警告：${firstWarning?.message ?? ''}`;
  } else {
    summary = '已通过分钟级模型兼容性校验。';
  }

  return {
    status: hasError ? 'fail' : warningCount > 0 ? 'warn' : 'pass',
    summary,
    issues,
    featureDiff: {
      missingRequired,
      missingRecommended,
      typeMismatches,
      highMissingRatio
    },
    timestamp: new Date().toISOString()
  };
}

function isMinuteLevelModel(model: CurrentModelInfo | null) {
  if (!model) {
    return false;
  }
  return model.requiredTimeframe.endsWith('m');
}

function resolveConverterState(
  converter: ConverterOption,
  dataset: DatasetRow,
  model: CurrentModelInfo | null
) {
  if (!model) {
    return { disabled: false, reason: '' };
  }

  if (!model.allowedConverters.includes(converter.id)) {
    return { disabled: true, reason: '模型未允许该转换器。' };
  }

  if (!converter.supportedModes.includes(model.featureModes[0])) {
    return { disabled: true, reason: '转换器不支持当前模型的特征模式。' };
  }

  if (converter.allowedFamilies && !converter.allowedFamilies.includes(model.family)) {
    return { disabled: true, reason: '仅适用于其他模型家族。' };
  }

  if (!converter.supportsMinuteGranularity && isMinuteLevelModel(model)) {
    return { disabled: true, reason: '不支持分钟级数据。' };
  }

  if (!converter.supportedModes.includes(dataset.featureMode)) {
    return { disabled: false, reason: '需先生成目标模式特征。' };
  }

  return { disabled: false, reason: '' };
}

function formatTimestamp(timestamp: string | null | undefined) {
  if (!timestamp) {
    return '—';
  }
  const date = new Date(timestamp);
  if (Number.isNaN(date.getTime())) {
    return timestamp;
  }
  return date.toLocaleString();
}

function DatasetWorkbench() {
  const [currentModel, setCurrentModel] = useState<CurrentModelInfo | null>(null);
  const [datasets, setDatasets] = useState<DatasetRow[]>([]);
  const [selectedDatasetId, setSelectedDatasetId] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [syntheticEnabled, setSyntheticEnabled] = useState<boolean>(false);
  const [createDrawerOpen, setCreateDrawerOpen] = useState(false);
  const [createForm, setCreateForm] = useState<DatasetSplitFormState>({
    symbol: '',
    intervals: ['1m'],
    lookback: 256,
    synthetic: false,
    split: 'train',
    startAt: '',
    endAt: ''
  });
  const [createError, setCreateError] = useState<string | null>(null);
  const [createSubmitting, setCreateSubmitting] = useState(false);
  // 顶部提示 Banner 文案
  const [bannerMessage, setBannerMessage] = useState<string | null>(null);
  const [defaults, setDefaults] = useState<{
    cachePath: string;
    defaultSymbol: string;
    defaultInterval: string;
    sequenceLength: number;
  } | null>(null);
  const [symbolFilter, setSymbolFilter] = useState('');
  const [timeframeFilter, setTimeframeFilter] = useState('');
  const [converterOptions, setConverterOptions] = useState<ConverterOption[]>([]);

  const datasetFromSplit = useCallback(
    (split: CachedDatasetSplit, converters: ConverterOption[]): DatasetRow => {
      const schema: FeatureField[] = (split.features ?? []).map((name) => ({
        name,
        type: 'number'
      }));
      const record: DatasetRecord = {
        id: split.id,
        name: composeDatasetName({
          symbol: split.symbol,
          interval: split.interval,
          split: split.split,
          lookbackWindow: split.lookbackWindow,
          synthetic: split.synthetic
        }),
        symbol: split.symbol,
        timeframe: split.interval,
        sequenceLength: split.rows,
        featureMode: 'tabular',
        labelType: 'regression',
        converterId: null,
        converters,
        schema,
        multiscaleBuckets: [],
        startAt: split.startAt,
        endAt: split.endAt,
        split: split.split,
        lookback: split.lookback ?? split.rows,
        synthetic: Boolean(split.synthetic)
      };
      return normaliseDataset(record);
    },
    []
  );

  useEffect(() => {
    let cancelled = false;
    async function hydrate() {
      try {
        const [modelResponse, catalogResponse, splitsResponse] = await Promise.all([
          // Backend returns a list for models/current; we only use it optionally
          // Keep type broad to avoid runtime issues when mapping fields.
          modelOpsClient.get<any>('models/current'),
          modelOpsClient.get<ModelCatalogResponse>('model_catalog', {
            query: { supported: 'true' }
          }),
          modelOpsClient.get<CachedDatasetSplitResponse>('datasets/splits')
        ]);

        if (cancelled) {
          return;
        }

        const directModel = (modelResponse as CurrentModelResponse)?.currentModel ?? null;
        const activationList = Array.isArray(modelResponse)
          ? (modelResponse as ActivationOverview[])
          : [];
        const activation = activationList[0] ?? null;
        const catalogModels = (catalogResponse.models ?? []) as ApiCatalogModel[];
        const activeCatalog = resolveActiveCatalogModel(catalogModels, activation);
        const resolvedCurrentModel = directModel ?? buildCurrentModel(activation, activeCatalog);
        const converters = buildConverterOptions(
          (catalogResponse.converters ?? []) as ApiDatasetConverter[],
          resolvedCurrentModel
        );

        setCurrentModel(resolvedCurrentModel);
        setConverterOptions(converters);

        const normalised = (splitsResponse.splits ?? []).map((split) =>
          datasetFromSplit(split, converters)
        );
        setDatasets(normalised);
        // 不再自动选中首条分片，保持用户选择自由
        setSyntheticEnabled(Boolean((splitsResponse as any).syntheticEnabled ?? (splitsResponse as any).synthetic_enabled));
        setDefaults(((splitsResponse as any).defaults ?? null) as any);
        setError(null);
      } catch (err) {
        console.warn('Failed to load cached dataset splits', err);
        if (!cancelled) {
          setError('无法加载数据集缓存列表，请检查 Model Ops 服务。');
          setDatasets([]);
        }
      } finally {
        if (!cancelled) {
          setLoading(false);
        }
      }
    }

    void hydrate();
    return () => {
      cancelled = true;
    };
  }, [datasetFromSplit]);

  const selectedDataset = useMemo(
    () => datasets.find((dataset) => dataset.id === selectedDatasetId) ?? null,
    [datasets, selectedDatasetId]
  );
  const availableSymbols = useMemo(() => {
    const set = new Set<string>();
    datasets.forEach((dataset) => {
      if (dataset.symbol) {
        set.add(dataset.symbol);
      }
    });
    return Array.from(set).sort();
  }, [datasets]);
  const availableTimeframes = useMemo(() => {
    const set = new Set<string>();
    datasets.forEach((dataset) => {
      if (dataset.timeframe) {
        set.add(dataset.timeframe);
      }
    });
    return Array.from(set).sort((a, b) => {
      const aIndex = TIMEFRAME_ORDER.indexOf(a);
      const bIndex = TIMEFRAME_ORDER.indexOf(b);
      if (aIndex === -1 || bIndex === -1) {
        return a.localeCompare(b);
      }
      return aIndex - bIndex;
    });
  }, [datasets]);
  const filteredDatasets = useMemo(() => {
    const symbolQuery = symbolFilter.trim().toLowerCase();
    const timeframeQuery = timeframeFilter.trim().toLowerCase();
    return datasets.filter((dataset) => {
      const symbolMatch = symbolQuery
        ? dataset.symbol.toLowerCase().includes(symbolQuery) ||
          dataset.name.toLowerCase().includes(symbolQuery)
        : true;
      const timeframeMatch = timeframeQuery
        ? dataset.timeframe.toLowerCase().includes(timeframeQuery)
        : true;
      return symbolMatch && timeframeMatch;
    });
  }, [datasets, symbolFilter, timeframeFilter]);

  const minuteModel = isMinuteLevelModel(currentModel);

  function updateDataset(datasetId: string, updater: (dataset: DatasetRow) => DatasetRow) {
    setDatasets((current) =>
      current.map((dataset) => (dataset.id === datasetId ? updater(dataset) : dataset))
    );
  }

  async function handleRunCompatibility(datasetId: string) {
    try {
      const resp = await modelOpsClient.get<DatasetSplitFeatureResponse>(`datasets/splits/${datasetId}/features`);
      const stats = resp?.statistics ?? [];
      const byName = new Map(stats.map((s) => [s.feature, s] as const));
      const splitName = resp?.split;
      const lookbackValue = resp?.lookback;
      const syntheticFlag = resp?.synthetic;
      updateDataset(datasetId, (dataset) => {
        const schema = dataset.schema.map((field) => {
          const stat = byName.get(field.name);
          return stat ? { ...field, missingRatio: stat.missingRatio ?? field.missingRatio } : field;
        });
        const updatedSplit = splitName ?? dataset.split;
        const computedLookback = lookbackValue ?? dataset.lookback ?? dataset.sequenceLength;
        const hasFiniteLookback =
          typeof computedLookback === 'number' && Number.isFinite(computedLookback);
        const numericLookback = hasFiniteLookback ? (computedLookback as number) : undefined;
        const lookbackLabel = numericLookback
          ? `${numericLookback.toLocaleString()} bars`
          : undefined;
        const synthetic = syntheticFlag ?? dataset.synthetic ?? false;
        const updated: DatasetRow = {
          ...dataset,
          schema,
          split: updatedSplit,
          lookback: numericLookback ?? dataset.lookback,
          synthetic,
          sequenceLength: numericLookback ?? dataset.sequenceLength,
          name: composeDatasetName({
            symbol: dataset.symbol,
            interval: dataset.timeframe,
            split: updatedSplit ?? undefined,
            lookbackWindow: lookbackLabel,
            synthetic
          })
        };
        if (!currentModel) {
          return {
            ...updated,
            compatibility: {
              ...updated.compatibility,
              checkedAt: new Date().toISOString(),
              summary: '尚未检测到当前激活模型。',
              status: 'pending',
              history: updated.compatibility.history
            }
          };
        }
        const evaluation = evaluateCompatibility(updated, currentModel);
        // 在界面顶部显示简要提示，并打开详情抽屉
        const errCount = evaluation.issues.filter((i) => i.severity === 'error').length;
        const warnCount = evaluation.issues.filter((i) => i.severity === 'warning').length;
        setBannerMessage(
          `已完成${synthetic ? '（合成增强）' : ''}兼容性校验：错误 ${errCount}，警告 ${warnCount}。`
        );
        setSelectedDatasetId(datasetId);
        setDrawerOpen(true);
        return {
          ...updated,
          compatibility: {
            status: evaluation.status,
            checkedAt: evaluation.timestamp,
            summary: evaluation.summary,
            issues: evaluation.issues,
            history: [
              {
                status: evaluation.status,
                timestamp: evaluation.timestamp,
                summary: evaluation.summary,
                issues: evaluation.issues,
                converterId: updated.converterId
              },
              ...updated.compatibility.history
            ],
            featureDiff: evaluation.featureDiff
          }
        };
      });
    } catch (err) {
      console.error('Failed to run compatibility', err);
      updateDataset(datasetId, (dataset) => ({
        ...dataset,
        compatibility: {
          ...dataset.compatibility,
          checkedAt: new Date().toISOString(),
          summary: '兼容性校验失败，请稍后重试。',
          status: 'fail'
        }
      }));
      setBannerMessage('兼容性校验失败，请稍后重试。');
    }
  }

  function handleViewMapping(datasetId: string) {
    setSelectedDatasetId(datasetId);
    setDrawerOpen(true);
  }

  function handleCloseDrawer() {
    setDrawerOpen(false);
  }

  function handleSetDefaultConverter(datasetId: string) {
    if (!currentModel) {
      return;
    }
    updateDataset(datasetId, (dataset) => {
      const preferred = dataset.converters.find(
        (converter) => converter.id === currentModel.preferredConverter
      );
      const nextConverter = preferred ? preferred.id : currentModel.preferredConverter;
      try {
        localStorage.setItem(`converter:${datasetId}`, nextConverter ?? '');
        void modelOpsClient.post('telemetry/events', {
          kind: 'set-default-converter',
          datasetId,
          converterId: nextConverter
        });
      } catch {}
      const updated: DatasetRow = {
        ...dataset,
        converterId: nextConverter
      };
      if (currentModel) {
        const evaluation = evaluateCompatibility(updated, currentModel);
        updated.compatibility = {
          status: evaluation.status,
          checkedAt: evaluation.timestamp,
          summary: evaluation.summary,
          issues: evaluation.issues,
          history: [
            {
              status: evaluation.status,
              timestamp: evaluation.timestamp,
              summary: evaluation.summary,
              issues: evaluation.issues,
              converterId: nextConverter
            },
            ...dataset.compatibility.history
          ],
          featureDiff: evaluation.featureDiff
        };
      }
      return updated;
    });
    setSelectedDatasetId(datasetId);
    setDrawerOpen(true);
  }

  function handleConverterChange(datasetId: string, converterId: string) {
    if (!currentModel) {
      return;
    }
    try {
      localStorage.setItem(`converter:${datasetId}`, converterId ?? '');
      void modelOpsClient.post('telemetry/events', {
        kind: 'change-converter',
        datasetId,
        converterId
      });
    } catch {}
    updateDataset(datasetId, (dataset) => {
      const updated: DatasetRow = {
        ...dataset,
        converterId
      };
      const evaluation = evaluateCompatibility(updated, currentModel);
      updated.compatibility = {
        status: evaluation.status,
        checkedAt: evaluation.timestamp,
        summary: evaluation.summary,
        issues: evaluation.issues,
        history: [
          {
            status: evaluation.status,
            timestamp: evaluation.timestamp,
            summary: evaluation.summary,
            issues: evaluation.issues,
            converterId
          },
          ...dataset.compatibility.history
        ],
        featureDiff: evaluation.featureDiff
      };
      return updated;
    });
  }

  async function handleToggleSynthetic() {
    const next = !syntheticEnabled;
    try {
      await modelOpsClient.post<boolean>('datasets/synthetic', { enabled: next });
      setSyntheticEnabled(next);
      setLoading(true);
      const splitsResponse = await modelOpsClient.get<CachedDatasetSplitResponse>('datasets/splits');
      const normalised = (splitsResponse.splits ?? []).map((split) =>
        datasetFromSplit(split, converterOptions)
      );
      setDatasets(normalised);
    } catch (err) {
      console.error('Failed to toggle synthetic', err);
    } finally {
      setLoading(false);
    }
  }

  function handleOpenCreateSplit() {
    setCreateForm((prev) => ({
      symbol: defaults?.defaultSymbol ?? prev.symbol ?? '',
      intervals: [defaults?.defaultInterval ?? prev.intervals[0] ?? '1m'],
      lookback: defaults?.sequenceLength ?? prev.lookback ?? 256,
      synthetic: syntheticEnabled,
      split: 'train',
      startAt: '',
      endAt: ''
    }));
    setCreateError(null);
    setCreateDrawerOpen(true);
  }

  function handleEditSplit(dataset: DatasetRow) {
    // Convert UTC to local YYYY-MM-DD for date input
    const toLocalDate = (isoStr: string) => {
      const d = new Date(isoStr);
      return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
    };

    setCreateForm({
      symbol: dataset.symbol,
      intervals: [dataset.timeframe],
      lookback: dataset.lookback ?? dataset.sequenceLength,
      synthetic: dataset.synthetic ?? false,
      split: dataset.split ?? 'train',
      startAt: dataset.startAt ? toLocalDate(dataset.startAt) : '',
      endAt: dataset.endAt ? toLocalDate(dataset.endAt) : ''
    });
    setCreateError(null);
    setCreateDrawerOpen(true);
  }

  function handleDismissCreateDrawer() {
    if (createSubmitting) {
      return;
    }
    setCreateDrawerOpen(false);
    setCreateError(null);
  }

  async function handleSubmitCreateSplit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const trimmedSymbol = createForm.symbol.trim();
    const selectedIntervals = Array.from(
      new Set(
        createForm.intervals
          .map((interval) => interval.trim())
          .filter(Boolean)
      )
    );
    if (!trimmedSymbol) {
      setCreateError('请填写交易对符号。');
      return;
    }
    if (selectedIntervals.length === 0) {
      setCreateError('请选择时间粒度。');
      return;
    }
    if (!Number.isFinite(createForm.lookback) || createForm.lookback < 1) {
      setCreateError('Lookback 需为正整数。');
      return;
    }
    if (!createForm.startAt || !createForm.endAt) {
      setCreateError('请填写开始时间和结束时间。');
      return;
    }
    const lookbackValue = Math.max(1, Math.trunc(createForm.lookback));
    setCreateForm((prev) => ({
      ...prev,
      symbol: trimmedSymbol,
      intervals: selectedIntervals,
      lookback: lookbackValue
    }));
    setCreateSubmitting(true);
    setCreateError(null);
    setError(null);
    setLoading(true);
    try {
      const payloadBase: Record<string, any> = {
        symbol: trimmedSymbol,
        lookback: lookbackValue,
        split: createForm.split,
        synthetic: createForm.synthetic
      };
      
      if (createForm.startAt) {
        // Send naive string; backend interprets as NY time and converts to UTC
        payloadBase.start_at = `${createForm.startAt}T00:00:00`;
      }
      if (createForm.endAt) {
        // Send naive string; backend interprets as NY time and converts to UTC
        payloadBase.end_at = `${createForm.endAt}T23:59:59`;
      }

      const results = await Promise.allSettled(
        selectedIntervals.map((interval) =>
          modelOpsClient.post<CachedDatasetSplit>('datasets/splits', {
            ...payloadBase,
            interval
          })
        )
      );
      const created = results
        .filter((result): result is PromiseFulfilledResult<CachedDatasetSplit> => result.status === 'fulfilled')
        .map((result) => result.value);
      const failures = results.filter((result) => result.status === 'rejected');
      if (created.length === 0) {
        throw new Error('no split created');
      }
      const records = created.map((split) => datasetFromSplit(split, converterOptions));
      setDatasets((prev) => {
        const existing = prev.filter((d) => !records.some((record) => record.id === d.id));
        return [...records, ...existing];
      });
      setSelectedDatasetId(records[0]?.id ?? null);
      if (records.length === 1) {
        setBannerMessage(
          `已生成${createForm.synthetic ? '（含合成数据）' : ''}训练分片：${records[0].name}`
        );
      } else {
        setBannerMessage(
          `已生成${createForm.synthetic ? '（含合成数据）' : ''}${records.length} 个时间粒度分片。`
        );
      }
      if (failures.length) {
        setCreateError(`部分时间粒度生成失败（成功 ${created.length}/${selectedIntervals.length}）。`);
      } else {
        setCreateDrawerOpen(false);
      }
    } catch (err) {
      console.error('Failed to generate split', err);
      setCreateError('生成训练分片失败，请确认本地蜡烛缓存可用。');
      setError('生成训练分片失败，请确认本地蜡烛缓存可用。');
    } finally {
      setCreateSubmitting(false);
      setLoading(false);
    }
  }

  async function handleDeleteSplit(datasetId: string) {
    try {
      await modelOpsClient.delete(`datasets/cache/${datasetId}`);
      setDatasets((prev) => prev.filter((d) => d.id !== datasetId));
    } catch (err) {
      console.error('Failed to delete split', err);
      setError('删除缓存分片失败。');
    }
  }

  return (
    <div className={styles.container}>
      <div className={styles.infoBar}>
        <div className={styles.infoTitleGroup}>
          <Text tone="strong">当前模型</Text>
          {currentModel ? (
            <Heading as="h2" level="section" className={styles.infoHeading}>
              {currentModel.displayName}（{currentModel.version}）
            </Heading>
          ) : (
            <Heading as="h2" level="section" className={styles.infoHeading}>
              正在加载模型信息…
            </Heading>
          )}
          {currentModel?.notes ? (
            <Text tone="muted" className={styles.infoNotes}>
              {currentModel.notes}
            </Text>
          ) : null}
        </div>
        <div className={styles.infoMeta}>
          <div className={styles.infoItem}>
            <span className={styles.infoLabel}>模型家族</span>
            <span className={styles.infoValue}>{currentModel?.family ?? '—'}</span>
          </div>
          <div className={styles.infoItem}>
            <span className={styles.infoLabel}>输入粒度</span>
            <span className={styles.infoValue}>{currentModel?.requiredTimeframe ?? '—'}</span>
          </div>
          <div className={styles.infoItem}>
            <span className={styles.infoLabel}>特征模式</span>
            <span className={styles.infoValue}>
              {currentModel ? formatFeatureMode(currentModel.featureModes[0]) : '—'}
            </span>
          </div>
          <div className={styles.infoItem}>
            <span className={styles.infoLabel}>任务类型</span>
            <span className={styles.infoValue}>{currentModel?.labelType ?? '—'}</span>
          </div>
          <div className={styles.infoItem}>
            <span className={styles.infoLabel}>默认转换器</span>
            <span className={styles.infoValue}>{currentModel?.preferredConverter ?? '—'}</span>
          </div>
        </div>
      </div>

      {bannerMessage ? (
        <div role="status" aria-live="polite">
          <Text tone="strong">{bannerMessage}</Text>
          <button
            type="button"
            className={styles.linkButton}
            onClick={() => setBannerMessage(null)}
          >
            知道了
          </button>
        </div>
      ) : null}

      <PanelCard title="数据集兼容性概览" className={styles.tableCard}>
        <div className={styles.tableActions}>
          <div>
            <button type="button" className={styles.linkButton} onClick={handleOpenCreateSplit}>
              生成训练分片
            </button>
          </div>
          <div className={styles.filterRow}>
            <label className={styles.filterField}>
              交易对
              <input
                value={symbolFilter}
                onChange={(event) => setSymbolFilter(event.target.value)}
                placeholder="输入交易对或关键字"
                list="dataset-symbol-hints"
                className={styles.filterInput}
              />
              {availableSymbols.length ? (
                <datalist id="dataset-symbol-hints">
                  {availableSymbols.map((symbol) => (
                    <option key={symbol} value={symbol} />
                  ))}
                </datalist>
              ) : null}
            </label>
            <label className={styles.filterField}>
              时间粒度
              <input
                value={timeframeFilter}
                onChange={(event) => setTimeframeFilter(event.target.value)}
                placeholder="例如 1m"
                list="dataset-timeframe-hints"
                className={styles.filterInput}
              />
              {availableTimeframes.length ? (
                <datalist id="dataset-timeframe-hints">
                  {availableTimeframes.map((timeframe) => (
                    <option key={timeframe} value={timeframe} />
                  ))}
                </datalist>
              ) : null}
            </label>
            <button
              type="button"
              className={styles.secondaryButton}
              onClick={() => {
                setSymbolFilter('');
                setTimeframeFilter('');
              }}
              disabled={!symbolFilter && !timeframeFilter}
            >
              清空筛选
            </button>
          </div>
          <div className={styles.toggleWrapper}>
            <label>
              <input type="checkbox" checked={syntheticEnabled} onChange={handleToggleSynthetic} /> 合成数据
            </label>
          </div>
        </div>
        {loading ? (
          <Text tone="muted">正在加载数据集列表…</Text>
        ) : error ? (
          <Text className={styles.error}>{error}</Text>
        ) : datasets.length === 0 ? (
          <Text tone="muted">尚未缓存任何数据集，请先生成缓存分片。</Text>
        ) : filteredDatasets.length === 0 ? (
          <Text tone="muted">没有匹配筛选条件的数据集。</Text>
        ) : (
          <div className={styles.tableWrapper}>
            <table className={styles.table}>
              <thead>
                <tr>
                  <th>数据集</th>
                  <th>开始时间</th>
                  <th>结束时间</th>
                  <th>时间粒度</th>
                  <th>特征模式</th>
                  <th>校验状态</th>
                  <th>最近校验</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                {filteredDatasets.map((dataset) => (
                  <tr key={dataset.id} className={clsx(selectedDatasetId === dataset.id && styles.activeRow)}>
                    <td>
                      <div className={styles.datasetName}>{dataset.name}</div>
                      <Text tone="muted" className={styles.datasetMeta}>
                        {dataset.symbol} · 标签：{dataset.labelType}
                      </Text>
                      <Text tone="muted" className={styles.datasetMeta}>
                        分片：{dataset.split ? dataset.split.toUpperCase() : '未标记'} · 窗口：
                        {(dataset.lookback ?? dataset.sequenceLength).toLocaleString()} bars
                        {dataset.synthetic ? ' · 合成增强' : ''}
                      </Text>
                      <Text className={styles.summaryText}>{dataset.compatibility.summary}</Text>
                    </td>
                    <td>{formatTimestamp(dataset.startAt)}</td>
                    <td>{formatTimestamp(dataset.endAt)}</td>
                    <td>{dataset.timeframe}</td>
                    <td>{formatFeatureMode(dataset.featureMode)}</td>
                    <td>
                      <span className={clsx(styles.statusBadge, statusClass(dataset.compatibility.status))}>
                        {statusLabel(dataset.compatibility.status)}
                      </span>
                    </td>
                    <td>{formatTimestamp(dataset.compatibility.checkedAt)}</td>
                    <td>
                      <div className={styles.rowActions}>
                        <button
                          type="button"
                          className={styles.linkButton}
                          onClick={() => handleRunCompatibility(dataset.id)}
                        >
                          运行兼容性校验
                        </button>
                        <button
                          type="button"
                          className={styles.linkButton}
                          onClick={() => handleViewMapping(dataset.id)}
                        >
                          查看转换映射
                        </button>
                        <button
                          type="button"
                          className={styles.linkButton}
                          onClick={() => handleSetDefaultConverter(dataset.id)}
                        >
                          设置默认转换器
                        </button>
                        <button
                          type="button"
                          className={styles.linkButton}
                          onClick={() => handleDeleteSplit(dataset.id)}
                        >
                          删除缓存
                        </button>
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </PanelCard>

      {createDrawerOpen ? (
        <div
          className={styles.createOverlay}
          role="dialog"
          aria-modal="true"
          aria-labelledby="create-split-heading"
          onClick={handleDismissCreateDrawer}
        >
          <form
            className={styles.createDrawer}
            onSubmit={handleSubmitCreateSplit}
            onClick={(event) => event.stopPropagation()}
          >
            <div className={styles.createHeader}>
              <Heading as="h2" level="section" id="create-split-heading">
                生成训练分片
              </Heading>
              <button
                type="button"
                className={styles.dismissButton}
                onClick={handleDismissCreateDrawer}
                disabled={createSubmitting}
              >
                关闭
              </button>
            </div>
            <div className={styles.createField}>
              <label htmlFor="split-symbol" className={styles.createLabel}>
                交易对
              </label>
              <input
                id="split-symbol"
                name="symbol"
                className={styles.createInput}
                type="text"
                autoComplete="off"
                value={createForm.symbol}
                onChange={(event) =>
                  setCreateForm((prev) => ({ ...prev, symbol: event.target.value }))
                }
                placeholder={defaults?.defaultSymbol ?? '如：BTCUSDT'}
              />
            </div>
            <div className={styles.createField}>
              <label htmlFor="split-type" className={styles.createLabel}>
                数据集用途
              </label>
              <select
                id="split-type"
                name="split"
                className={styles.createInput}
                value={createForm.split}
                onChange={(event) =>
                  setCreateForm((prev) => ({ ...prev, split: event.target.value }))
                }
              >
                <option value="train">训练集 (Train)</option>
                <option value="validation">验证集 (Validation)</option>
                <option value="test">测试集 (Test)</option>
              </select>
            </div>
            <div className={styles.createField}>
              <label htmlFor="split-interval" className={styles.createLabel}>
                时间粒度
              </label>
              <select
                id="split-interval"
                name="intervals"
                className={styles.createInput}
                multiple
                value={createForm.intervals}
                onChange={(event) => {
                  const options = Array.from(event.target.selectedOptions).map((option) => option.value);
                  setCreateForm((prev) => ({ ...prev, intervals: options }));
                }}
              >
                {TIMEFRAME_ORDER.map((interval) => (
                  <option key={interval} value={interval}>
                    {interval}
                  </option>
                ))}
              </select>
            </div>
            <div className={styles.createField}>
              <label htmlFor="split-lookback" className={styles.createLabel}>
                Lookback（bars）
              </label>
              <input
                id="split-lookback"
                name="lookback"
                className={styles.createInput}
                type="number"
                min={1}
                step={1}
                value={createForm.lookback}
                onChange={(event) => {
                  const value = Number.parseInt(event.target.value, 10);
                  setCreateForm((prev) => ({
                    ...prev,
                    lookback: Number.isNaN(value) ? prev.lookback : value
                  }));
                }}
              />
            </div>
            <div className={styles.createField}>
              <label htmlFor="split-start" className={styles.createLabel}>
                开始时间
              </label>
              <input
                id="split-start"
                name="startAt"
                className={styles.createInput}
                type="date"
                required
                value={createForm.startAt}
                onChange={(event) =>
                  setCreateForm((prev) => ({ ...prev, startAt: event.target.value }))
                }
              />
            </div>
            <div className={styles.createField}>
              <label htmlFor="split-end" className={styles.createLabel}>
                结束时间
              </label>
              <input
                id="split-end"
                name="endAt"
                className={styles.createInput}
                type="date"
                required
                value={createForm.endAt}
                onChange={(event) =>
                  setCreateForm((prev) => ({ ...prev, endAt: event.target.value }))
                }
              />
            </div>
            <label className={styles.createCheckbox} htmlFor="split-synthetic">
              <input
                id="split-synthetic"
                type="checkbox"
                checked={createForm.synthetic}
                onChange={(event) =>
                  setCreateForm((prev) => ({ ...prev, synthetic: event.target.checked }))
                }
              />
              <span>使用合成数据增强</span>
            </label>
            {createError ? <Text className={styles.error}>{createError}</Text> : null}
            <div className={styles.createActions}>
              <button
                type="button"
                className={styles.secondaryButton}
                onClick={handleDismissCreateDrawer}
                disabled={createSubmitting}
              >
                取消
              </button>
              <button
                type="submit"
                className={styles.primaryButton}
                disabled={createSubmitting}
              >
                {createSubmitting ? '生成中…' : '生成分片'}
              </button>
            </div>
          </form>
        </div>
      ) : null}

      {drawerOpen && selectedDataset ? (
        <aside className={styles.drawer} aria-label="数据集详情">
          <div className={styles.drawerHeader}>
            <Heading as="h2" level="section">
              {selectedDataset.name} 详情
            </Heading>
            <button type="button" className={styles.closeButton} onClick={handleCloseDrawer}>
              关闭
            </button>
          </div>
          <div className={styles.drawerSection}>
            <Heading as="h3" level="subsection" id="converter-heading">
              转换器设置
            </Heading>
            <label className={styles.drawerLabel} htmlFor="default-converter">
              默认转换器
            </label>
            <select
              id="default-converter"
              className={styles.drawerSelect}
              value={selectedDataset.converterId ?? ''}
              onChange={(event) => handleConverterChange(selectedDataset.id, event.target.value)}
            >
              <option value="" disabled>
                请选择转换器
              </option>
              {selectedDataset.converters.map((converter) => {
                const state = resolveConverterState(converter, selectedDataset, currentModel);
                return (
                  <option key={converter.id} value={converter.id} disabled={state.disabled} title={state.reason}>
                    {converter.label}
                    {state.disabled ? `（${state.reason}）` : ''}
                  </option>
                );
              })}
            </select>
            {minuteModel ? (
              <Text tone="muted" className={styles.drawerHint}>
                当前模型要求分钟级数据，禁用的选项不支持该粒度。
              </Text>
            ) : null}
            <ul className={styles.converterList} aria-labelledby="converter-heading">
              {selectedDataset.converters.map((converter) => {
                const state = resolveConverterState(converter, selectedDataset, currentModel);
                return (
                  <li key={converter.id}>
                    <Text tone="strong">{converter.label}</Text>
                    <Text tone="muted">
                      支持模式：{converter.supportedModes.map((mode) => formatFeatureMode(mode)).join('、')}
                    </Text>
                    <Text tone="muted">{converter.description ?? '—'}</Text>
                    {state.disabled && <Text className={styles.converterWarning}>{state.reason}</Text>}
                  </li>
                );
              })}
            </ul>
          </div>

          <div className={styles.drawerSection}>
            <Heading as="h3" level="subsection" id="history-heading">
              兼容性历史
            </Heading>
            {selectedDataset.compatibility.history.length === 0 ? (
              <Text tone="muted">尚无历史记录。</Text>
            ) : (
              <ol className={styles.historyList} aria-labelledby="history-heading">
                {selectedDataset.compatibility.history.map((entry, index) => (
                  <li key={`${entry.timestamp}-${index}`}>
                    <div className={styles.historyHeader}>
                      <span className={clsx(styles.statusBadge, statusClass(entry.status))}>
                        {statusLabel(entry.status)}
                      </span>
                      <span>{formatTimestamp(entry.timestamp)}</span>
                    </div>
                    <Text>{entry.summary}</Text>
                  </li>
                ))}
              </ol>
            )}
          </div>

          <div className={styles.drawerSection}>
            <Heading as="h3" level="subsection">
              特征差异
            </Heading>
            <div className={styles.featureDiff}>
              <div>
                <Text tone="strong">缺少必备特征</Text>
                {selectedDataset.compatibility.featureDiff.missingRequired.length ? (
                  <ul>
                    {selectedDataset.compatibility.featureDiff.missingRequired.map((feature) => (
                      <li key={feature}>{feature}</li>
                    ))}
                  </ul>
                ) : (
                  <Text tone="muted">已满足所有必备特征。</Text>
                )}
              </div>
              <div>
                <Text tone="strong">建议补充</Text>
                {selectedDataset.compatibility.featureDiff.missingRecommended.length ? (
                  <ul>
                    {selectedDataset.compatibility.featureDiff.missingRecommended.map((feature) => (
                      <li key={feature}>{feature}</li>
                    ))}
                  </ul>
                ) : (
                  <Text tone="muted">推荐特征已齐全。</Text>
                )}
              </div>
              <div>
                <Text tone="strong">类型不匹配</Text>
                {selectedDataset.compatibility.featureDiff.typeMismatches.length ? (
                  <ul>
                    {selectedDataset.compatibility.featureDiff.typeMismatches.map((mismatch) => (
                      <li key={mismatch.name}>
                        {mismatch.name}：期望 {mismatch.expectedType}，实际 {mismatch.actualType}
                      </li>
                    ))}
                  </ul>
                ) : (
                  <Text tone="muted">类型一致。</Text>
                )}
              </div>
              <div>
                <Text tone="strong">缺失率预警</Text>
                {selectedDataset.compatibility.featureDiff.highMissingRatio.length ? (
                  <ul>
                    {selectedDataset.compatibility.featureDiff.highMissingRatio.map((feature) => (
                      <li key={feature}>{feature}</li>
                    ))}
                  </ul>
                ) : (
                  <Text tone="muted">缺失率均在阈值内。</Text>
                )}
              </div>
            </div>
          </div>

          <div className={styles.drawerSection}>
            <Heading as="h3" level="subsection">
              校验详情
            </Heading>
            {selectedDataset.compatibility.issues.length === 0 ? (
              <Text tone="muted">暂无异常记录。</Text>
            ) : (
              <ul className={styles.issueList}>
                {selectedDataset.compatibility.issues.map((issue, index) => (
                  <li key={`${issue.code}-${index}`} className={clsx(issue.severity === 'error' ? styles.issueError : styles.issueWarning)}>
                    {issue.message}
                  </li>
                ))}
              </ul>
            )}
          </div>
        </aside>
      ) : null}
    </div>
  );
}

export default DatasetWorkbench;
