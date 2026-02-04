import { useEffect, useMemo, useState } from 'react';
import { PanelCard, Heading, Text } from '@ui-kit';
import clsx from 'clsx';
import { Link } from 'react-router-dom';
import { modelOpsClient } from '../../../services/api/client';
import { useAppSelector } from '../../../store/hooks';
import styles from './JobCreationWizard.module.css';
import { RESOURCE_TEMPLATES_UPDATED_EVENT } from './templateEvents';
import type { TrainingMonitorSnapshot, TrainingJobSummary } from './TrainingMonitorDrawer';

type JobType = 'train' | 'optimize';

interface FusionDefaults {
  horizon: string;
  lookback: string;
  fusionStrategy: string;
  window: string;
}

interface ResourceTemplate {
  id: string;
  name: string;
  description?: string;
  resources: {
    cpu: number;
    memoryGb: number;
    gpu?: number;
  };
}

interface ModelVersionSummary {
  version: string;
  metrics: Record<string, number>;
  job_id?: string;
  metadata?: Record<string, unknown> | null;
}

interface ModelSummary {
  name: string;
  displayName?: string;
  latestVersion?: string;
  latestVersionMetadata?: ModelVersionSummary | null;
}

interface ModelRegistryResponse {
  models: ModelSummary[];
}

interface DatasetFeatureStatistic {
  feature: string;
  mean: number;
  std: number;
  min: number;
  max: number;
  missingRatio?: number | null;
}

interface DatasetFeaturePreviewResponse {
  statistics: DatasetFeatureStatistic[];
  warnings: string[];
}

interface SyntheticControls {
  maxRows: number;
  noiseLevel: number;
  seasonalResample?: string;
}

interface TemplateResponse {
  templates: ResourceTemplate[];
}

interface DefaultsResponse {
  defaults: FusionDefaults;
  synthetic: SyntheticControls;
}

interface DatasetDefinition {
  id: string;
  symbol: string;
  interval: string;
  split: string;
  createdAt: string;
  updatedAt: string;
  rows?: number;
  startAt?: string;
  endAt?: string;
}

interface DatasetDefinitionResponse {
  datasets: DatasetDefinition[];
}

const FAVORITES_KEY = 'modelOps.favoriteResourceTemplates';

function humanizeModelName(name: string) {
  if (!name) {
    return 'Trend model';
  }
  return name
    .split(/[_\-\s]+/)
    .filter(Boolean)
    .map((segment) => segment.charAt(0).toUpperCase() + segment.slice(1))
    .join(' ');
}

function formatDatasetLabel(split: DatasetDefinition) {
  const range = split.startAt && split.endAt
    ? `${split.startAt.slice(0, 10)} → ${split.endAt.slice(0, 10)}`
    : '未指定区间';
  const splitLabel = split.split ? split.split.toUpperCase() : 'SPLIT';
  return `${split.symbol} • ${split.interval} • ${splitLabel} • ${range}`;
}

function formatNumber(value: number) {
  if (!Number.isFinite(value)) {
    return '—';
  }
  if (Math.abs(value) >= 1_000_000) {
    return `${(value / 1_000_000).toFixed(1)}M`;
  }
  if (Math.abs(value) >= 1_000) {
    return `${(value / 1_000).toFixed(1)}K`;
  }
  return value.toLocaleString();
}

function formatDuration(seconds: number) {
  if (!Number.isFinite(seconds) || seconds <= 0) {
    return '—';
  }
  if (seconds < 60) {
    return `${Math.max(5, Math.round(seconds / 5) * 5)} 秒`;
  }
  const minutes = seconds / 60;
  if (minutes < 90) {
    return `${minutes.toFixed(1)} 分钟`;
  }
  const hours = minutes / 60;
  return `${hours.toFixed(1)} 小时`;
}

function describeTrainingSummary(training: TrainingJobSummary | null) {
  if (!training) {
    return '尚无训练记录。';
  }
  const statusMap: Record<TrainingJobSummary['status'], string> = {
    succeeded: '成功',
    failed: '失败',
    cancelled: '已取消'
  };
  const statusLabel = statusMap[training.status] ?? '进行中';
  const timestamp = training.finishedAt
    ? new Date(training.finishedAt).toLocaleString()
    : '进行中';
  const metricSummary = Object.entries(training.metrics ?? {})
    .map(([name, value]) => `${name}: ${value}`)
    .join(' · ');
  const summary = training.summary || metricSummary || '暂无指标数据';
  return `${statusLabel} · ${timestamp} · ${summary}`;
}

type EnvironmentStatus = 'pending' | 'ready' | 'warning' | 'blocked';

interface EnvironmentAssessment {
  status: EnvironmentStatus;
  score: number;
  warnings: string[];
  passes: string[];
}

type TemplateModelType = 'accelerated' | 'balanced' | 'memoryOptimised' | 'lightweight';

const TEMPLATE_GROUP_META: Record<TemplateModelType, { label: string; hint: string }> = {
  accelerated: {
    label: '深度序列/大型模型',
    hint: 'GPU 加速，适合 Transformer、TFT 等高复杂度模型'
  },
  balanced: {
    label: '标准训练',
    hint: '通用配置，适合常规趋势预测训练任务'
  },
  memoryOptimised: {
    label: '特征工程与树模型',
    hint: '高内存配置，适合 CPU 密集或大特征场景'
  },
  lightweight: {
    label: '快速实验/回归验证',
    hint: '资源占用小，适合调试或小样本实验'
  }
};

function inferTemplateModelType(template: ResourceTemplate): TemplateModelType {
  const { cpu, memoryGb, gpu } = template.resources;
  if ((gpu ?? 0) >= 2) {
    return 'accelerated';
  }
  if ((gpu ?? 0) === 1) {
    return 'accelerated';
  }
  if (memoryGb >= 64 || cpu >= 16) {
    return 'memoryOptimised';
  }
  if (cpu <= 4 && memoryGb <= 16) {
    return 'lightweight';
  }
  return 'balanced';
}

function assessEnvironment(
  template: ResourceTemplate | null,
  dataset: DatasetDefinition | null,
  featurePreview: DatasetFeaturePreviewResponse | null,
  useSynthetic: boolean,
  syntheticRows: number
): EnvironmentAssessment {
  if (!template || !dataset) {
    return {
      status: 'pending',
      score: 0.5,
      warnings: ['选择数据集与资源模板后可查看环境自检结果。'],
      passes: []
    };
  }

  const warnings: string[] = [];
  const passes: string[] = [];
  let score = 1;

  if ((template.resources.gpu ?? 0) > 0) {
    passes.push('GPU 加速可用');
  } else {
    passes.push('CPU 资源可用');
  }

  if (template.resources.memoryGb >= 48) {
    passes.push('内存容量适合中等规模样本');
  }

  const rowCount = dataset.rows ?? 0;
  const featureCount = featurePreview?.statistics.length ?? 0;

  if (rowCount > 250_000 && template.resources.gpu === undefined) {
    warnings.push('数据行数较大，建议使用包含 GPU 的模板。');
    score -= 0.25;
  }

  if (featureCount > 48 && template.resources.memoryGb < 48) {
    warnings.push('特征数量较多，当前内存配置可能不足。');
    score -= 0.2;
  }

  if (useSynthetic && rowCount > 0 && syntheticRows > rowCount * 0.6) {
    warnings.push('合成样本超过原始样本 60%，训练耗时可能显著增加。');
    score -= 0.2;
  }

  const missingHeavyFeature = featurePreview?.statistics.some(
    (stat) => (stat.missingRatio ?? 0) > 0.1
  );
  if (missingHeavyFeature) {
    warnings.push('部分特征缺失率超过 10%，请确认预处理步骤。');
    score -= 0.15;
  }

  const status: EnvironmentStatus = warnings.length === 0
    ? 'ready'
    : score < 0.4
      ? 'blocked'
      : 'warning';

  score = Math.max(0.2, Math.min(score, 1));

  return {
    status,
    score,
    warnings,
    passes
  };
}

function determineRecommendation(
  dataset: DatasetDefinition | null,
  featurePreview: DatasetFeaturePreviewResponse | null
): TemplateModelType {
  if (!dataset) {
    return 'balanced';
  }

  const rowCount = dataset.rows ?? 0;
  const featureCount = featurePreview?.statistics.length ?? 0;

  if (rowCount > 200_000 || (featureCount > 48 && rowCount > 120_000)) {
    return 'accelerated';
  }

  const highVariance = featurePreview?.statistics.some((stat) => stat.std > Math.abs(stat.mean) * 2);
  if (featureCount > 48 || highVariance) {
    return 'memoryOptimised';
  }

  if (rowCount > 0 && rowCount < 50_000 && featureCount < 24) {
    return 'lightweight';
  }

  return 'balanced';
}

function JobCreationWizard() {
  const registryEntries = useAppSelector((state) => state.registry.entries);
  const [jobType, setJobType] = useState<JobType>('train');
  const [name, setName] = useState('');
  const [trainDatasetId, setTrainDatasetId] = useState('');
  const [validationDatasetId, setValidationDatasetId] = useState('');
  const [testDatasetId, setTestDatasetId] = useState('');
  const [datasetSplits, setDatasetSplits] = useState<DatasetDefinition[]>([]);
  const [templates, setTemplates] = useState<ResourceTemplate[]>([]);
  const [templateRefreshKey, setTemplateRefreshKey] = useState(0);
  const [defaults, setDefaults] = useState<FusionDefaults | null>(null);
  const [syntheticControls, setSyntheticControls] = useState<SyntheticControls | null>(null);
  const [selectedTemplateId, setSelectedTemplateId] = useState('');
  const [useSyntheticRows, setUseSyntheticRows] = useState(true);
  const [syntheticRowLimit, setSyntheticRowLimit] = useState(0);
  const [syntheticNoise, setSyntheticNoise] = useState(0);
  const [favoriteTemplateIds, setFavoriteTemplateIds] = useState<string[]>([]);
  const [submitting, setSubmitting] = useState(false);
  const [submitMessage, setSubmitMessage] = useState<string | null>(null);
  const [isNameTouched, setIsNameTouched] = useState(false);
  const [modelSummaries, setModelSummaries] = useState<ModelSummary[]>([]);
  const [modelSummaryStatus, setModelSummaryStatus] = useState<'idle' | 'loading' | 'ready' | 'error'>('idle');
  const [trainingSnapshot, setTrainingSnapshot] = useState<TrainingMonitorSnapshot | null>(null);
  const [trainingStatus, setTrainingStatus] = useState<'idle' | 'loading' | 'ready' | 'error'>('idle');
  const [featurePreview, setFeaturePreview] = useState<DatasetFeaturePreviewResponse | null>(null);
  const [featureStatus, setFeatureStatus] = useState<'idle' | 'loading' | 'ready' | 'error'>('idle');

  useEffect(() => {
    const stored = localStorage.getItem(FAVORITES_KEY);
    if (stored) {
      try {
        setFavoriteTemplateIds(JSON.parse(stored));
      } catch (error) {
        console.warn('Failed to parse favorite templates cache', error);
      }
    }
  }, []);

  useEffect(() => {
    async function loadModelSummaries() {
      setModelSummaryStatus('loading');
      try {
        const response = await modelOpsClient.get<ModelRegistryResponse>('models');
        setModelSummaries(response.models ?? []);
        setModelSummaryStatus('ready');
      } catch (error) {
        console.warn('Unable to load registry models for wizard', error);
        setModelSummaries([]);
        setModelSummaryStatus('error');
      }
    }

    if (modelSummaryStatus === 'idle') {
      void loadModelSummaries();
    }
  }, [modelSummaryStatus]);

  useEffect(() => {
    async function loadDatasetSplits() {
      try {
        const response = await modelOpsClient.get<DatasetDefinitionResponse>('datasets/splits');
        const fetchedSplits = [...(response.datasets ?? [])].sort((a, b) => {
          const aTime = new Date(a.createdAt).getTime();
          const bTime = new Date(b.createdAt).getTime();
          if (Number.isNaN(aTime) && Number.isNaN(bTime)) {
            return 0;
          }
          if (Number.isNaN(aTime)) {
            return 1;
          }
          if (Number.isNaN(bTime)) {
            return -1;
          }
          return bTime - aTime;
        });
        setDatasetSplits(fetchedSplits);
      } catch (error) {
        console.warn('Unable to load dataset definitions for job wizard', error);
        setDatasetSplits([]);
      }
    }

    void loadDatasetSplits();
  }, []);

  useEffect(() => {
    if (datasetSplits.length === 0) {
      setTrainDatasetId((current) => (current ? '' : current));
      setValidationDatasetId((current) => (current ? '' : current));
      setTestDatasetId((current) => (current ? '' : current));
      return;
    }

    const resolveDefault = (split: string) =>
      datasetSplits.find((dataset) => (dataset.split ?? '').toLowerCase() === split) ??
      datasetSplits[0];

    const trainDefault = resolveDefault('train');
    const validationDefault = resolveDefault('validation');
    const testDefault = resolveDefault('test');

    setTrainDatasetId((current) => {
      if (current && datasetSplits.some((split) => split.id === current)) {
        return current;
      }
      return trainDefault?.id ?? '';
    });
    setValidationDatasetId((current) => {
      if (current && datasetSplits.some((split) => split.id === current)) {
        return current;
      }
      return validationDefault?.id ?? '';
    });
    setTestDatasetId((current) => {
      if (current && datasetSplits.some((split) => split.id === current)) {
        return current;
      }
      return testDefault?.id ?? '';
    });
  }, [datasetSplits]);

  useEffect(() => {
    async function loadDefaults() {
      try {
        const defaultsResponse = await modelOpsClient.get<DefaultsResponse>('fusion/defaults');
        setDefaults(defaultsResponse.defaults);
        setSyntheticControls(defaultsResponse.synthetic);
        if (defaultsResponse.synthetic) {
          setSyntheticRowLimit(defaultsResponse.synthetic.maxRows);
          setSyntheticNoise(defaultsResponse.synthetic.noiseLevel);
        }
      } catch (error) {
        console.warn('Unable to load job wizard defaults', error);
      }
    }

    void loadDefaults();
  }, []);

  useEffect(() => {
    async function loadTemplatesList() {
      try {
        const response = await modelOpsClient.get<TemplateResponse>('resources/templates');
        setTemplates(response.templates ?? []);
      } catch (error) {
        console.warn('Unable to load resource templates', error);
        setTemplates([]);
      }
    }

    void loadTemplatesList();
  }, [templateRefreshKey]);

  useEffect(() => {
    function handleTemplateUpdate() {
      setTemplateRefreshKey((current) => current + 1);
    }

    window.addEventListener(RESOURCE_TEMPLATES_UPDATED_EVENT, handleTemplateUpdate);
    return () => {
      window.removeEventListener(RESOURCE_TEMPLATES_UPDATED_EVENT, handleTemplateUpdate);
    };
  }, []);

  useEffect(() => {
    setSelectedTemplateId((current) => {
      if (templates.length === 0) {
        return '';
      }

      if (current && templates.some((template) => template.id === current)) {
        return current;
      }

      return templates[0].id;
    });
  }, [templates]);

  useEffect(() => {
    if (!trainDatasetId) {
      setFeaturePreview(null);
      setFeatureStatus('idle');
      return;
    }

    setFeatureStatus('loading');
    async function loadFeaturePreview(splitId: string) {
      try {
        const response = await modelOpsClient.get<DatasetFeaturePreviewResponse>(
          `datasets/splits/${encodeURIComponent(splitId)}/features`
        );
        setFeaturePreview(response);
        setFeatureStatus('ready');
      } catch (error) {
        console.warn('Failed to load dataset feature preview', error);
        setFeaturePreview(null);
        setFeatureStatus('error');
      }
    }

    void loadFeaturePreview(trainDatasetId);
  }, [trainDatasetId]);

  const candidateModelKey = registryEntries[0]?.name ?? modelSummaries[0]?.name ?? '';

  useEffect(() => {
    if (!candidateModelKey) {
      setTrainingSnapshot(null);
      setTrainingStatus('idle');
      return;
    }

    setTrainingStatus('loading');
    async function loadTrainingSnapshot(modelKey: string) {
      try {
        const response = await modelOpsClient.get<TrainingMonitorSnapshot>('training/monitor', {
          query: { model_key: modelKey }
        });
        setTrainingSnapshot(response);
        setTrainingStatus('ready');
      } catch (error) {
        console.warn('Failed to load training monitor snapshot for wizard', error);
        setTrainingSnapshot(null);
        setTrainingStatus('error');
      }
    }

    void loadTrainingSnapshot(candidateModelKey);
  }, [candidateModelKey]);

  useEffect(() => {
    localStorage.setItem(FAVORITES_KEY, JSON.stringify(favoriteTemplateIds));
  }, [favoriteTemplateIds]);

  const selectedTrainDataset = useMemo(
    () => datasetSplits.find((split) => split.id === trainDatasetId) ?? null,
    [datasetSplits, trainDatasetId]
  );
  const selectedValidationDataset = useMemo(
    () => datasetSplits.find((split) => split.id === validationDatasetId) ?? null,
    [datasetSplits, validationDatasetId]
  );
  const selectedTestDataset = useMemo(
    () => datasetSplits.find((split) => split.id === testDatasetId) ?? null,
    [datasetSplits, testDatasetId]
  );

  const recommendedName = useMemo(() => {
    const registryName = registryEntries[0]?.name ?? 'trend_probability';
    const humanised = humanizeModelName(registryName);
    if (selectedTrainDataset) {
      return `${humanised} • ${selectedTrainDataset.symbol} (${selectedTrainDataset.interval})`;
    }
    return `${humanised} job`;
  }, [registryEntries, selectedTrainDataset]);

  useEffect(() => {
    if (!isNameTouched) {
      setName(recommendedName);
    }
  }, [isNameTouched, recommendedName]);

  const selectedTemplate = useMemo(
    () => templates.find((template) => template.id === selectedTemplateId) ?? null,
    [templates, selectedTemplateId]
  );

  const templateGroups = useMemo(() => {
    const groups: Record<TemplateModelType, ResourceTemplate[]> = {
      accelerated: [],
      balanced: [],
      memoryOptimised: [],
      lightweight: []
    };
    templates.forEach((template) => {
      const group = inferTemplateModelType(template);
      groups[group].push(template);
    });
    return (Object.keys(groups) as TemplateModelType[])
      .map((id) => ({ id, templates: groups[id] }))
      .filter((entry) => entry.templates.length > 0);
  }, [templates]);

  const recommendedGroup = useMemo(
    () => determineRecommendation(selectedTrainDataset, featurePreview),
    [featurePreview, selectedTrainDataset]
  );

  const adaptationHint = useMemo(() => {
    if (!selectedTrainDataset) {
      return '选择数据集后会给出推荐模板。';
    }
    if (recommendedGroup === 'accelerated') {
      return '检测到大规模数据，推荐使用 GPU 加速模板以保持训练吞吐。';
    }
    if (recommendedGroup === 'memoryOptimised') {
      return '特征数量较多，建议选择高内存模板以避免 OOM。';
    }
    if (recommendedGroup === 'lightweight') {
      return '数据规模较小，可使用轻量模板快速迭代。';
    }
    return '标准模板适合当前数据规模，可根据需求调整。';
  }, [recommendedGroup, selectedTrainDataset]);

  const latestTraining: TrainingJobSummary | null = useMemo(() => {
    if (!trainingSnapshot) {
      return null;
    }
    if (trainingSnapshot.activeJob && trainingSnapshot.activeJob.status === 'running') {
      return {
        jobId: trainingSnapshot.activeJob.jobId,
        modelKey: trainingSnapshot.activeJob.modelKey,
        datasetId: trainingSnapshot.activeJob.datasetId,
        status: 'succeeded',
        finishedAt: undefined,
        metrics: {},
        summary: `任务进行中 · ${Math.round(trainingSnapshot.activeJob.progress)}%`
      };
    }
    return trainingSnapshot.history?.[trainingSnapshot.history.length - 1] ?? null;
  }, [trainingSnapshot]);

  const environmentAssessment = useMemo(
    () =>
      assessEnvironment(
        selectedTemplate,
        selectedTrainDataset,
        featurePreview,
        useSyntheticRows,
        syntheticRowLimit
      ),
    [featurePreview, selectedTrainDataset, selectedTemplate, syntheticRowLimit, useSyntheticRows]
  );

  const trainingDescription = useMemo(() => {
    if (trainingStatus === 'loading') {
      return '加载训练记录…';
    }
    if (trainingStatus === 'error') {
      return '无法获取训练记录';
    }
    return describeTrainingSummary(latestTraining);
  }, [latestTraining, trainingStatus]);

  const trainingEstimate = useMemo(() => {
    if (!selectedTemplate || !selectedTrainDataset) {
      return null;
    }

    const cpuFactor = Math.max(1, selectedTemplate.resources.cpu);
    const gpuBoost = selectedTemplate.resources.gpu ? 1.5 : 1;
    const memoryFactor = Math.max(1, selectedTemplate.resources.memoryGb / 16);
    const rowFactor = Math.max(1, selectedTrainDataset.rows ?? 0);
    const featureFactor = Math.max(1, featurePreview?.statistics.length ?? 0);

    const syntheticMultiplier = useSyntheticRows
      ? 1 + Math.min(0.8, syntheticRowLimit / rowFactor)
      : 1;
    const environmentMultiplier = environmentAssessment.score > 0
      ? 1 / environmentAssessment.score
      : 1;

    const baseSeconds =
      ((rowFactor * Math.log(featureFactor + 1)) / (cpuFactor * gpuBoost)) * (1.2 / memoryFactor);

    const meanSeconds = Math.max(300, baseSeconds * syntheticMultiplier * environmentMultiplier);
    const spread = Math.max(120, meanSeconds * 0.25);
    const lowerSeconds = Math.max(180, meanSeconds - spread);
    const upperSeconds = meanSeconds + spread;
    const confidence = environmentAssessment.score >= 0.85
      ? '高'
      : environmentAssessment.score >= 0.65
        ? '中'
        : '低';

    return {
      meanSeconds,
      lowerSeconds,
      upperSeconds,
      confidence
    };
  }, [environmentAssessment, selectedTrainDataset, selectedTemplate, syntheticRowLimit, useSyntheticRows, featurePreview]);

  const activeModelSummary = useMemo(() => {
    if (!candidateModelKey) {
      return null;
    }
    return modelSummaries.find((model) => model.name === candidateModelKey) ?? modelSummaries[0] ?? null;
  }, [candidateModelKey, modelSummaries]);

  function handleNameChange(event: React.ChangeEvent<HTMLInputElement>) {
    if (!isNameTouched) {
      setIsNameTouched(true);
    }
    setName(event.target.value);
  }

  async function handleSubmit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setSubmitting(true);
    setSubmitMessage(null);

    const endpoint = jobType === 'train' ? 'train_jobs' : 'optimize_jobs';

    if (!selectedTemplateId) {
      setSubmitMessage('Select a resource template before launching the job.');
      setSubmitting(false);
      return;
    }

    const trainDataset = selectedTrainDataset;
    const validationDataset = selectedValidationDataset;
    const testDataset = selectedTestDataset;
    const features = featurePreview?.statistics.map((stat) => stat.feature) ?? [];

    if (jobType === 'train') {
      if (!trainDataset || !validationDataset) {
        setSubmitMessage('请选择训练与验证数据集后再提交训练任务。');
        setSubmitting(false);
        return;
      }
      if (!trainDataset.startAt || !trainDataset.endAt) {
        setSubmitMessage('训练数据集缺少开始或结束时间，请重新注册。');
        setSubmitting(false);
        return;
      }
      if (features.length === 0) {
        setSubmitMessage('训练数据集尚未生成特征摘要，请先加载特征预览。');
        setSubmitting(false);
        return;
      }
    }

    try {
      const trimmedName = name.trim();
      const payload: Record<string, unknown> = {
        name: trimmedName,
        resource_template: selectedTemplateId,
        fusion: {}
      };

      if (jobType === 'train' && trainDataset && validationDataset) {
        payload.symbol = trainDataset.symbol;
        payload.timeframe = trainDataset.interval;
        payload.start_at = trainDataset.startAt;
        payload.end_at = trainDataset.endAt;
        payload.features = features;
        payload.train_dataset_id = trainDataset.id;
        payload.validation_dataset_id = validationDataset.id;
        if (testDataset) {
          payload.test_dataset_id = testDataset.id;
        }
      }

      if (jobType === 'train' && useSyntheticRows) {
        payload.synthetic_rows = syntheticRowLimit;
      }

      await modelOpsClient.post(endpoint, payload);
      setSubmitMessage('Job submitted successfully. Track its progress from the experiments dashboard.');
      setIsNameTouched(false);
      setName('');
    } catch (error) {
      console.error('Failed to create job', error);
      setSubmitMessage('Job launch failed. Check the API logs for additional context.');
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div className={styles.wrapper}>
      <PanelCard title="Job type">
        <div className={styles.segmentedControl} role="tablist" aria-label="Job type selector">
          <button
            type="button"
            className={clsx(styles.segment, jobType === 'train' && styles.activeSegment)}
            onClick={() => setJobType('train')}
          >
            <Heading as="span" level="subsection">Train job</Heading>
          <Text tone="muted">Optimise weights using current fusion defaults</Text>
          </button>
          <button
            type="button"
            className={clsx(styles.segment, jobType === 'optimize' && styles.activeSegment)}
            onClick={() => setJobType('optimize')}
          >
            <Heading as="span" level="subsection">Optimisation sweep</Heading>
            <Text tone="muted">Scan hyper-parameters via synthetic augmentations</Text>
          </button>
        </div>
      </PanelCard>
      <PanelCard title="Model summary">
        {modelSummaryStatus === 'loading' ? (
          <Text tone="muted">加载模型摘要…</Text>
        ) : activeModelSummary ? (
          <div className={styles.modelSummaryGrid}>
            <div>
              <Heading as="h3" level="subsection">
                {activeModelSummary.displayName ?? humanizeModelName(activeModelSummary.name)}
              </Heading>
              <dl className={styles.definitionList}>
                <div>
                  <dt>Registry key</dt>
                  <dd>{activeModelSummary.name}</dd>
                </div>
                <div>
                  <dt>Latest version</dt>
                  <dd>{activeModelSummary.latestVersion ?? '—'}</dd>
                </div>
                <div>
                  <dt>最近训练</dt>
                  <dd>{trainingDescription}</dd>
                </div>
              </dl>
            </div>
            {activeModelSummary.latestVersionMetadata?.metrics && (
              <div>
                <Heading as="h3" level="subsection">关键指标</Heading>
                <ul className={styles.metricList}>
                  {Object.entries(activeModelSummary.latestVersionMetadata.metrics).map(([metric, value]) => (
                    <li key={metric}>
                      <span>{metric}</span>
                      <strong>{typeof value === 'number' ? value.toFixed(4) : value}</strong>
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </div>
        ) : modelSummaryStatus === 'error' ? (
          <Text tone="muted">无法加载模型摘要，请检查 Registry 服务。</Text>
        ) : (
          <Text tone="muted">暂无模型信息，等待 Registry 初始化。</Text>
        )}
      </PanelCard>
      <PanelCard title="Configuration">
        <form className={styles.form} onSubmit={handleSubmit}>
          <label className={styles.label}>
            Display name
            <input value={name} onChange={handleNameChange} placeholder="Alpha Fusion" required />
          </label>
          <label className={styles.label}>
            训练数据集
            <select
              value={trainDatasetId}
              onChange={(event) => setTrainDatasetId(event.target.value)}
              required={jobType === 'train'}
              disabled={datasetSplits.length === 0}
            >
              <option value="" disabled>
                {datasetSplits.length ? '选择训练数据集' : '暂无数据集'}
              </option>
              {datasetSplits.map((split) => (
                <option key={split.id} value={split.id}>
                  {formatDatasetLabel(split)}
                </option>
              ))}
            </select>
          </label>
          <label className={styles.label}>
            验证数据集
            <select
              value={validationDatasetId}
              onChange={(event) => setValidationDatasetId(event.target.value)}
              required={jobType === 'train'}
              disabled={datasetSplits.length === 0}
            >
              <option value="" disabled>
                {datasetSplits.length ? '选择验证数据集' : '暂无数据集'}
              </option>
              {datasetSplits.map((split) => (
                <option key={split.id} value={split.id}>
                  {formatDatasetLabel(split)}
                </option>
              ))}
            </select>
          </label>
          <label className={styles.label}>
            测试数据集（可选）
            <select
              value={testDatasetId}
              onChange={(event) => setTestDatasetId(event.target.value)}
              disabled={datasetSplits.length === 0}
            >
              <option value="">不使用测试集</option>
              {datasetSplits.map((split) => (
                <option key={split.id} value={split.id}>
                  {formatDatasetLabel(split)}
                </option>
              ))}
            </select>
          </label>
          {datasetSplits.length === 0 && (
            <Text tone="muted">请先在数据集工作台注册数据集。</Text>
          )}
          {defaults && (
            <div className={styles.defaultsGrid}>
              <div>
                <Heading as="h3" level="subsection">Fusion defaults</Heading>
                <dl className={styles.definitionList}>
                  <div>
                    <dt>Lookback</dt>
                    <dd>{defaults.lookback}</dd>
                  </div>
                  <div>
                    <dt>Horizon</dt>
                    <dd>{defaults.horizon}</dd>
                  </div>
                  <div>
                    <dt>Strategy</dt>
                    <dd>{defaults.fusionStrategy}</dd>
                  </div>
                  <div>
                    <dt>Window</dt>
                    <dd>{defaults.window}</dd>
                  </div>
                </dl>
              </div>
              <div>
                <Heading as="h3" level="subsection">Synthetic row controls</Heading>
                <label className={styles.inlineLabel}>
                  <input
                    type="checkbox"
                    checked={useSyntheticRows}
                    onChange={(event) => setUseSyntheticRows(event.target.checked)}
                  />
                  Enable synthetic rows
                </label>
                <label className={styles.label}>
                  Maximum synthetic rows
                  <input
                    type="number"
                    value={syntheticRowLimit}
                    onChange={(event) => setSyntheticRowLimit(Number(event.target.value))}
                    min={0}
                    step={1}
                    max={syntheticControls?.maxRows ?? undefined}
                    disabled={!useSyntheticRows}
                  />
                </label>
                <label className={styles.label}>
                  Noise level (0–1 scale)
                  <input
                    type="number"
                    value={syntheticNoise}
                    onChange={(event) => setSyntheticNoise(Number(event.target.value))}
                    min={0}
                    max={syntheticControls ? Math.max(1, syntheticControls.noiseLevel) : 1}
                    step={0.01}
                    disabled={!useSyntheticRows}
                  />
                </label>
                <Text tone="muted">Enter a fractional value such as 0.05 for 5% noise.</Text>
                {syntheticControls?.seasonalResample && (
                  <Text tone="muted">Resampling cadence: {syntheticControls.seasonalResample}</Text>
                )}
              </div>
            </div>
          )}
          <div>
            <div className={styles.templateSectionHeader}>
              <Heading as="h3" level="subsection">Resource template</Heading>
              <Link to="/trend/templates" className={styles.manageTemplatesLink}>
                Manage templates
              </Link>
            </div>
            <Text tone="muted" className={styles.adaptationHint}>
              {adaptationHint}
            </Text>
            {templates.length > 0 ? (
              <div className={styles.templateMatrix}>
                {templateGroups.map((group) => {
                  const meta = TEMPLATE_GROUP_META[group.id];
                  const isRecommended = group.id === recommendedGroup;
                  return (
                    <section key={group.id} className={styles.matrixGroup} aria-label={meta.label}>
                      <header className={styles.matrixHeader}>
                        <div>
                          <Heading as="h4" level="subsection">{meta.label}</Heading>
                          <Text tone="muted">{meta.hint}</Text>
                        </div>
                        {isRecommended && <span className={styles.recommendationBadge}>推荐</span>}
                      </header>
                      <div className={styles.templateList}>
                        {group.templates.map((template) => {
                          const isFavourite = favoriteTemplateIds.includes(template.id);
                          const isSelected = template.id === selectedTemplateId;
                          return (
                            <div
                              key={template.id}
                              role="button"
                              tabIndex={0}
                              aria-pressed={isSelected}
                              className={clsx(styles.templateCard, isSelected && styles.activeTemplate)}
                              onClick={() => setSelectedTemplateId(template.id)}
                              onKeyDown={(event) => {
                                if (event.key === 'Enter' || event.key === ' ') {
                                  event.preventDefault();
                                  setSelectedTemplateId(template.id);
                                }
                              }}
                            >
                              <div className={styles.templateHeader}>
                                <Heading as="span" level="subsection">{template.name}</Heading>
                                <div className={styles.templateActions}>
                                  <button
                                    type="button"
                                    className={clsx(styles.favouriteButton, isFavourite && styles.favouriteActive)}
                                    onClick={(event) => {
                                      event.stopPropagation();
                                      setFavoriteTemplateIds((prev) =>
                                        prev.includes(template.id)
                                          ? prev.filter((id) => id !== template.id)
                                          : [...prev, template.id]
                                      );
                                    }}
                                    aria-pressed={isFavourite}
                                    aria-label={isFavourite ? 'Remove from favourites' : 'Save template as favourite'}
                                  >
                                    ★
                                  </button>
                                  <Link
                                    to={`/trend/templates?clone=${encodeURIComponent(template.id)}`}
                                    className={styles.copyTemplateLink}
                                    onClick={(event) => event.stopPropagation()}
                                  >
                                    复制为自定义
                                  </Link>
                                </div>
                              </div>
                              <Text tone="muted">{template.description ?? 'No description provided'}</Text>
                              <dl className={styles.definitionList}>
                                <div>
                                  <dt>CPU</dt>
                                  <dd>{template.resources.cpu}</dd>
                                </div>
                                <div>
                                  <dt>Memory (GB)</dt>
                                  <dd>{template.resources.memoryGb}</dd>
                                </div>
                                <div>
                                  <dt>GPU</dt>
                                  <dd>{template.resources.gpu ?? '—'}</dd>
                                </div>
                              </dl>
                            </div>
                          );
                        })}
                      </div>
                    </section>
                  );
                })}
              </div>
            ) : (
              <div className={styles.emptyState}>
                <Heading as="h4" level="subsection">No resource templates yet</Heading>
                <Text tone="muted">
                  Create a resource template in the{' '}
                  <Link to="/trend/templates" className={styles.inlineLink}>
                    template manager
                  </Link>{' '}
                  to launch a job.
                </Text>
              </div>
            )}
          </div>
          <button
            type="submit"
            className={styles.primaryButton}
            disabled={submitting || templates.length === 0}
          >
            {submitting ? 'Submitting…' : jobType === 'train' ? 'Launch training job' : 'Launch optimisation sweep'}
          </button>
          {submitMessage && <Text tone="muted">{submitMessage}</Text>}
        </form>
      </PanelCard>
      <PanelCard title="Registry metadata">
        {activeModelSummary?.latestVersionMetadata?.metadata ? (
          <dl className={styles.metadataList}>
            {Object.entries(activeModelSummary.latestVersionMetadata.metadata).map(([key, value]) => (
              <div key={key}>
                <dt>{key}</dt>
                <dd>{typeof value === 'object' ? JSON.stringify(value) : String(value)}</dd>
              </div>
            ))}
          </dl>
        ) : (
          <Text tone="muted">当前版本尚未提供结构化元数据。</Text>
        )}
      </PanelCard>
      <PanelCard title="数据规模预览">
        {featureStatus === 'loading' ? (
          <Text tone="muted">正在加载数据规模与特征统计…</Text>
        ) : selectedTrainDataset ? (
          <div className={styles.datasetPreview}>
            <div className={styles.datasetHeadline}>
              <div>
                <Heading as="span" level="subsection">样本总数</Heading>
                <Text>
                  {selectedTrainDataset.rows !== undefined
                    ? formatNumber(selectedTrainDataset.rows)
                    : '—'}
                </Text>
              </div>
              <div>
                <Heading as="span" level="subsection">特征数量</Heading>
                <Text>{featurePreview?.statistics?.length ?? '—'}</Text>
              </div>
              <div>
                <Heading as="span" level="subsection">时间范围</Heading>
                <Text>
                  {selectedTrainDataset.startAt ? new Date(selectedTrainDataset.startAt).toLocaleString() : '—'}
                  {' → '}
                  {selectedTrainDataset.endAt ? new Date(selectedTrainDataset.endAt).toLocaleString() : '—'}
                </Text>
              </div>
            </div>
            {featurePreview?.warnings?.length ? (
              <ul className={styles.warningList}>
                {featurePreview.warnings.map((warning) => (
                  <li key={warning}>{warning}</li>
                ))}
              </ul>
            ) : null}
            {featurePreview?.statistics?.length ? (
              <div className={styles.featureGrid}>
                {featurePreview.statistics.slice(0, 6).map((stat) => (
                  <div key={stat.feature} className={styles.featureCard}>
                    <Heading as="span" level="subsection">{stat.feature}</Heading>
                    <Text tone="muted">均值 {stat.mean.toFixed(3)}</Text>
                    <Text tone="muted">标准差 {stat.std.toFixed(3)}</Text>
                    <Text tone="muted">最小 {stat.min.toFixed(3)} · 最大 {stat.max.toFixed(3)}</Text>
                    {stat.missingRatio !== null && stat.missingRatio !== undefined && (
                      <Text
                        tone="muted"
                        className={stat.missingRatio > 0.05 ? styles.criticalText : undefined}
                      >
                        缺失率 {(stat.missingRatio * 100).toFixed(1)}%
                      </Text>
                    )}
                  </div>
                ))}
              </div>
            ) : (
              <Text tone="muted">暂无特征统计数据，请先加载特征预览。</Text>
            )}
          </div>
        ) : (
          <Text tone="muted">选择数据集后查看样本规模与特征摘要。</Text>
        )}
      </PanelCard>
      <PanelCard title="训练时间估算">
        {trainingEstimate ? (
          <div className={styles.estimateGrid}>
            <div className={styles.estimateHighlight}>
              <Heading as="span" level="subsection">预计耗时</Heading>
              <Text>{`${formatDuration(trainingEstimate.lowerSeconds)} – ${formatDuration(
                trainingEstimate.upperSeconds
              )}`}</Text>
              <Text tone="muted">置信度：{trainingEstimate.confidence}</Text>
            </div>
            <div>
              <Heading as="span" level="subsection">环境自检</Heading>
              <div className={clsx(styles.statusBadge, styles[environmentAssessment.status])}>
                {environmentAssessment.status === 'ready'
                  ? '准备就绪'
                  : environmentAssessment.status === 'warning'
                  ? '存在风险'
                  : environmentAssessment.status === 'blocked'
                  ? '需调整配置'
                  : '待选择配置'}
              </div>
              {environmentAssessment.passes.length > 0 && (
                <ul className={styles.passList}>
                  {environmentAssessment.passes.map((item) => (
                    <li key={item}>{item}</li>
                  ))}
                </ul>
              )}
              {environmentAssessment.warnings.length > 0 && (
                <ul className={styles.warningList}>
                  {environmentAssessment.warnings.map((warning) => (
                    <li key={warning}>{warning}</li>
                  ))}
                </ul>
              )}
            </div>
          </div>
        ) : (
          <Text tone="muted">选择资源模板与数据集后可查看训练时间估算。</Text>
        )}
      </PanelCard>
      {selectedTemplate && (
        <PanelCard title="Template preview">
          <Heading as="h3" level="subsection">{selectedTemplate.name}</Heading>
          <Text tone="muted">{selectedTemplate.description ?? 'No description provided'}</Text>
          <div className={styles.previewGrid}>
            <div>
              <Heading as="span" level="subsection">CPU</Heading>
              <Text>{selectedTemplate.resources.cpu}</Text>
            </div>
            <div>
              <Heading as="span" level="subsection">Memory</Heading>
              <Text>{selectedTemplate.resources.memoryGb} GB</Text>
            </div>
            <div>
              <Heading as="span" level="subsection">GPU</Heading>
              <Text>{selectedTemplate.resources.gpu ?? 'None'}</Text>
            </div>
          </div>
        </PanelCard>
      )}
    </div>
  );
}

export default JobCreationWizard;
