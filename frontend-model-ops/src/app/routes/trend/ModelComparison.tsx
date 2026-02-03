import { useCallback, useEffect, useMemo, useState } from 'react';
import { PanelCard, Heading, Text } from '@ui-kit';
import clsx from 'clsx';
import { useNavigate } from 'react-router-dom';
import { modelOpsClient } from '../../../services/api/client';
import { useAppDispatch } from '../../../store/hooks';
import { appendEvent } from '../../../store/slices/eventsSlice';
import TrainingMonitorDrawer, {
  type TrainingMonitorSnapshot,
  type TrainingTelemetryEvent,
  type TrainingJobSummary
} from './TrainingMonitorDrawer';
import styles from './ModelComparison.module.css';

type ModelStatus = 'available' | 'maintenance' | 'deprecated';

interface CapabilityTag {
  id: string;
  label: string;
}

interface ModelCompatibility {
  status: 'compatible' | 'warning' | 'blocked';
  message?: string;
}

interface ModelLatestTraining extends TrainingJobSummary {
  summary: string;
}

interface CatalogModel {
  modelKey: string;
  displayName: string;
  version: string;
  family: string;
  status: ModelStatus;
  capabilities: CapabilityTag[];
  requiredGranularity: string;
  defaultConverter: string;
  latestTraining?: ModelLatestTraining;
  compatibility?: ModelCompatibility;
}

interface ApiCapabilityTag {
  key?: string;
  label?: string;
  description?: string | null;
}

interface ApiModelCompatibility {
  timeframes?: string[];
  min_sequence_length?: number | null;
  feature_modes?: string[];
  label_types?: string[];
  supported_converters?: string[];
  notes?: string | null;
}

interface ApiModelLatestTraining {
  version?: string;
  job_id?: string | null;
  status?: string | null;
  completed_at?: string | null;
  metrics?: Record<string, number> | null;
  dataset_id?: string | null;
  preferred_converter?: string | null;
  notes?: string | null;
  artifact_path?: string | null;
}

interface ApiCatalogModel {
  key?: string;
  display_name?: string;
  family?: string;
  granularity?: string;
  status?: string;
  default_converter?: string | null;
  supported?: boolean;
  documentation_url?: string | null;
  capabilities?: ApiCapabilityTag[];
  compatibility?: ApiModelCompatibility | null;
  latest_training?: ApiModelLatestTraining | null;
}

interface ModelCatalogResponse {
  models?: ApiCatalogModel[];
  total?: number;
}

interface ContextualSection {
  title: string;
  items: string[];
}

interface ContextualCopyResponse {
  modelKey: string;
  headline: string;
  summary: string;
  sections: ContextualSection[];
  compatibilityNotice?: {
    level: 'warning' | 'error';
    message: string;
  } | null;
  updatedAt?: string;
}

type CatalogStatus = 'idle' | 'loading' | 'ready' | 'error';
type ContextStatus = 'idle' | 'loading' | 'ready' | 'error';
type MonitorStatus = 'idle' | 'loading' | 'ready' | 'error';

function statusLabel(status: ModelStatus) {
  switch (status) {
    case 'maintenance':
      return '维护中';
    case 'deprecated':
      return '下线';
    default:
      return '可用';
  }
}

function formatCapabilities(capabilities: CapabilityTag[]) {
  if (!capabilities.length) {
    return '—';
  }
  return capabilities.map((capability) => capability.label).join(' · ');
}

function formatTimestamp(value?: string | null) {
  if (!value) {
    return '—';
  }
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return value;
  }
  return date.toLocaleString();
}

function describeLatestTraining(training?: ModelLatestTraining) {
  if (!training) {
    return '尚无训练记录';
  }
  const statusMap: Record<TrainingJobSummary['status'], string> = {
    succeeded: '成功',
    failed: '失败',
    cancelled: '已取消'
  };
  const statusLabelText = statusMap[training.status] ?? '进行中';
  const timestamp = training.finishedAt ? new Date(training.finishedAt).toLocaleString() : '进行中';
  const metricSummary = Object.entries(training.metrics ?? {})
    .map(([name, value]) => `${name} ${value}`)
    .join(' · ');
  const details = training.summary || metricSummary;
  return `最近训练：${statusLabelText} · ${timestamp}${details ? ` · ${details}` : ''}`;
}

function mapStatus(value?: string): ModelStatus {
  if (value === 'maintenance' || value === 'deprecated') {
    return value;
  }
  return 'available';
}

function mapCompatibility(compatibility?: ApiModelCompatibility | null): ModelCompatibility | undefined {
  if (!compatibility || !compatibility.notes) {
    return undefined;
  }
  return {
    status: 'warning',
    message: compatibility.notes ?? undefined
  };
}

function mapLatestTraining(latest?: ApiModelLatestTraining | null): ModelLatestTraining | undefined {
  if (!latest || !latest.version) {
    return undefined;
  }
  const metrics = latest.metrics ?? {};
  const summary = latest.notes
    ? latest.notes
    : Object.entries(metrics)
        .map(([key, value]) => `${key} ${value}`)
        .join(' · ');
  return {
    modelKey: '',
    jobId: latest.job_id ?? '',
    datasetId: latest.dataset_id ?? undefined,
    finishedAt: latest.completed_at ?? undefined,
    status: (latest.status as TrainingJobSummary['status']) ?? 'succeeded',
    metrics,
    summary: summary || '训练已完成'
  };
}

function mapCatalogModel(api: ApiCatalogModel): CatalogModel {
  const capabilities = Array.isArray(api.capabilities)
    ? api.capabilities
        .filter((entry) => entry && typeof entry === 'object')
        .map((entry) => ({
          id: entry.key ?? '',
          label: entry.label ?? entry.key ?? ''
        }))
        .filter((entry) => entry.id || entry.label)
    : [];
  const latestTraining = mapLatestTraining(api.latest_training ?? null);
  if (latestTraining) {
    latestTraining.modelKey = api.key ?? '';
  }
  const version = latestTraining?.finishedAt ? (api.latest_training?.version ?? '—') : api.latest_training?.version ?? '—';
  return {
    modelKey: api.key ?? '',
    displayName: api.display_name ?? api.key ?? '—',
    version,
    family: api.family ?? '—',
    status: mapStatus(api.status),
    capabilities,
    requiredGranularity: api.granularity ?? '—',
    defaultConverter: api.default_converter ?? '—',
    latestTraining,
    compatibility: mapCompatibility(api.compatibility ?? null)
  };
}

function updateLatestTraining(
  models: CatalogModel[],
  summary: TrainingJobSummary & { summary?: string }
) {
  return models.map((model) => {
    if (model.modelKey !== summary.modelKey) {
      return model;
    }
    const description = summary.summary
      ? summary.summary
      : Object.entries(summary.metrics ?? {})
          .map(([key, value]) => `${key} ${value}`)
          .join(' · ');
    return {
      ...model,
      latestTraining: {
        modelKey: summary.modelKey,
        jobId: summary.jobId,
        datasetId: summary.datasetId,
        finishedAt: summary.finishedAt,
        status: summary.status,
        metrics: summary.metrics ?? {},
        summary: description || '训练已完成'
      }
    };
  });
}

function ModelComparison() {
  const dispatch = useAppDispatch();
  const navigate = useNavigate();
  const [catalogStatus, setCatalogStatus] = useState<CatalogStatus>('idle');
  const [models, setModels] = useState<CatalogModel[]>([]);
  const [selectedFamily, setSelectedFamily] = useState('');
  const [selectedModelKey, setSelectedModelKey] = useState('');
  const [catalogError, setCatalogError] = useState<string | null>(null);
  const [contextStatus, setContextStatus] = useState<ContextStatus>('idle');
  const [contextError, setContextError] = useState<string | null>(null);
  const [contextualCopy, setContextualCopy] = useState<ContextualCopyResponse | null>(null);
  const [monitorStatus, setMonitorStatus] = useState<MonitorStatus>('idle');
  const [monitorSnapshot, setMonitorSnapshot] = useState<TrainingMonitorSnapshot | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [streamConnected, setStreamConnected] = useState(false);

  useEffect(() => {
    void loadCatalog();
  }, []);

  useEffect(() => {
    if (!models.length) {
      return;
    }
    if (!selectedFamily) {
      setSelectedFamily(models[0].family);
    }
  }, [models, selectedFamily]);

  useEffect(() => {
    if (!models.length) {
      return;
    }
    if (!selectedModelKey) {
      setSelectedModelKey(models[0].modelKey);
    }
  }, [models, selectedModelKey]);

  useEffect(() => {
    if (!selectedModelKey) {
      return;
    }
    setContextStatus('loading');
    setContextError(null);
    async function loadContext() {
      try {
        const response = await modelOpsClient.get<ContextualCopyResponse>(
          `models/${selectedModelKey}/contextual-copy`
        );
        setContextualCopy(response);
        setContextStatus('ready');
      } catch (error) {
        console.warn('Failed to load contextual copy', error);
        setContextualCopy(null);
        setContextStatus('error');
        setContextError('无法加载模型说明，请稍后重试。');
      }
    }

    void loadContext();
  }, [selectedModelKey]);

  const families = useMemo(() => {
    const unique = new Map<string, number>();
    models.forEach((model) => {
      unique.set(model.family, (unique.get(model.family) ?? 0) + 1);
    });
    return Array.from(unique.entries()).map(([family, count]) => ({ family, count }));
  }, [models]);

  const filteredModels = useMemo(() => {
    if (!selectedFamily) {
      return models;
    }
    return models.filter((model) => model.family === selectedFamily);
  }, [models, selectedFamily]);

  const selectedModel = useMemo(
    () => models.find((model) => model.modelKey === selectedModelKey) ?? null,
    [models, selectedModelKey]
  );

  const loadCatalog = useCallback(async () => {
    try {
      setCatalogStatus('loading');
      setCatalogError(null);
      const response = await modelOpsClient.get<ModelCatalogResponse>('model_catalog', {
        query: { supported: 'true' }
      });
      const supported = response.models ?? [];
      setModels(supported.map(mapCatalogModel).filter((model) => model.modelKey));
      setCatalogStatus('ready');
    } catch (error) {
      console.warn('Failed to load model catalog', error);
      setModels([]);
      setCatalogStatus('error');
      setCatalogError('无法加载模型目录，请检查网络或稍后重试。');
      try {
        await modelOpsClient.post('telemetry/events', {
          event: 'model_catalog_fetch_failed',
          timestamp: new Date().toISOString()
        });
      } catch (telemetryError) {
        console.warn('Failed to record telemetry event', telemetryError);
      }
    }
  }, []);

  const openDrawer = useCallback(() => {
    if (!selectedModelKey) {
      return;
    }
    setDrawerOpen(true);
  }, [selectedModelKey]);

  const closeDrawer = useCallback(() => {
    setDrawerOpen(false);
  }, []);

  const loadMonitor = useCallback(
    async (modelKey: string) => {
      try {
        setMonitorStatus('loading');
        const response = await modelOpsClient.get<TrainingMonitorSnapshot>('training/monitor', {
          query: { model_key: modelKey }
        });
        setMonitorSnapshot({
          modelKey: response.modelKey,
          activeJob: response.activeJob
            ? {
                ...response.activeJob,
                stages: response.activeJob.stages ?? [],
                logs: response.activeJob.logs ?? []
              }
            : null,
          history: response.history ?? []
        });
        setMonitorStatus('ready');
      } catch (error) {
        console.warn('Failed to load training monitor snapshot', error);
        setMonitorSnapshot(null);
        setMonitorStatus('error');
      }
    },
    []
  );

  useEffect(() => {
    if (!drawerOpen || !selectedModelKey) {
      return;
    }
    void loadMonitor(selectedModelKey);
  }, [drawerOpen, selectedModelKey, loadMonitor]);

  useEffect(() => {
    if (!drawerOpen || !selectedModelKey) {
      return;
    }
    async function recordViewEvent() {
      try {
        await modelOpsClient.post('telemetry/events', {
          event: 'model_training_monitor_viewed',
          modelKey: selectedModelKey,
          viewedAt: new Date().toISOString()
        });
      } catch (error) {
        console.warn('Failed to record training monitor view event', error);
      }
    }
    void recordViewEvent();
  }, [drawerOpen, selectedModelKey]);

  useEffect(() => {
    if (!drawerOpen || !selectedModelKey) {
      return;
    }
    const url = modelOpsClient.resolve('training/events', { model_key: selectedModelKey });
    const source = new EventSource(url);
    setStreamConnected(true);

    source.onmessage = (event) => {
      try {
        const payload = JSON.parse(event.data) as TrainingTelemetryEvent;
        dispatch(
          appendEvent({
            id: `${payload.type}-${payload.jobId}-${payload.timestamp}`,
            channel: 'training.telemetry',
            payload,
            receivedAt: new Date().toISOString()
          })
        );
        setMonitorSnapshot((current) => {
          const next = applyTelemetryEvent(current, payload);
          return next;
        });
        if (payload.type === 'training_job_completed' || payload.type === 'training_job_failed') {
          setModels((current) => updateLatestTraining(current, payload));
          if (typeof window !== 'undefined') {
            window.dispatchEvent(
              new CustomEvent('model-training-notification', {
                detail: {
                  modelKey: payload.modelKey,
                  status: payload.status,
                  summary: payload.summary ?? ''
                }
              })
            );
          }
        }
      } catch (error) {
        console.warn('Malformed training telemetry event', error);
      }
    };

    source.onerror = () => {
      setStreamConnected(false);
    };

    return () => {
      source.close();
    };
  }, [dispatch, drawerOpen, selectedModelKey]);

  const handleModelSelection = (modelKey: string) => {
    setSelectedModelKey(modelKey);
    const match = models.find((model) => model.modelKey === modelKey);
    if (match) {
      setSelectedFamily(match.family);
    }
  };

  function applyTelemetryEvent(
    snapshot: TrainingMonitorSnapshot | null,
    event: TrainingTelemetryEvent
  ): TrainingMonitorSnapshot {
    const baseSnapshot: TrainingMonitorSnapshot = snapshot
      ? {
          modelKey: event.modelKey,
          activeJob: snapshot.activeJob
            ? {
                ...snapshot.activeJob,
                stages: [...snapshot.activeJob.stages],
                logs: [...snapshot.activeJob.logs]
              }
            : null,
          history: [...snapshot.history]
        }
      : {
          modelKey: event.modelKey,
          activeJob: null,
          history: []
        };
    const stageFromEvent =
      event.type === 'training_progress_update' || event.type === 'training_stage_completed'
        ? event.stage
        : event.type === 'training_job_failed'
        ? event.failureStage
        : undefined;
    const job = baseSnapshot.activeJob && baseSnapshot.activeJob.jobId === event.jobId
      ? { ...baseSnapshot.activeJob }
      : {
          jobId: event.jobId,
          modelKey: event.modelKey,
          datasetId: event.datasetId,
          currentStage: stageFromEvent ?? baseSnapshot.activeJob?.currentStage ?? '准备中',
          status: 'running' as TrainingJobSummary['status'],
          progress: 0,
          elapsedSeconds: 0,
          gpuUtilisation: undefined,
          memoryUtilisation: undefined,
          stages: [],
          logs: []
        };

    function upsertStage(stageName: string, updater: (stage: typeof job.stages[number]) => void) {
      const existingIndex = job.stages.findIndex((stage) => stage.name === stageName);
      if (existingIndex >= 0) {
        const updated = { ...job.stages[existingIndex] };
        updater(updated);
        job.stages = [
          ...job.stages.slice(0, existingIndex),
          updated,
          ...job.stages.slice(existingIndex + 1)
        ];
      } else {
        const fresh = {
          name: stageName,
          status: 'running' as const,
          progress: 0,
          completedAt: undefined
        };
        updater(fresh);
        job.stages = [...job.stages, fresh];
      }
    }

    if (event.type === 'training_progress_update') {
      const progress = event.progress > 1 ? event.progress : event.progress * 100;
      job.currentStage = event.stage ?? job.currentStage;
      job.progress = Math.min(100, Math.max(0, progress));
      job.elapsedSeconds = event.elapsedSeconds ?? job.elapsedSeconds;
      job.gpuUtilisation = event.gpuUtilisation ?? job.gpuUtilisation;
      job.memoryUtilisation = event.memoryUtilisation ?? job.memoryUtilisation;
      if (event.stage) {
        upsertStage(event.stage, (stage) => {
          stage.status = 'running';
          stage.progress = job.progress;
        });
      }
      if (event.message) {
        const logEntry = { timestamp: event.timestamp, message: event.message };
        job.logs = [logEntry, ...job.logs].slice(0, 5);
      }
      return {
        ...baseSnapshot,
        activeJob: job
      };
    }

    if (event.type === 'training_stage_completed') {
      if (event.stage) {
        upsertStage(event.stage, (stage) => {
          stage.status = 'completed';
          stage.progress = 100;
          stage.completedAt = event.timestamp;
        });
      }
      job.currentStage = event.stage ?? job.currentStage;
      job.logs = [
        { timestamp: event.timestamp, message: `${event.stage ?? '阶段'} 已完成` },
        ...job.logs
      ].slice(0, 5);
      return {
        ...baseSnapshot,
        activeJob: job
      };
    }

    if (event.type === 'training_job_failed') {
      if (event.failureStage) {
        upsertStage(event.failureStage, (stage) => {
          stage.status = 'failed';
          stage.progress = stage.progress ?? 0;
          stage.completedAt = event.timestamp;
        });
      }
      job.status = 'failed';
      job.logs = [
        { timestamp: event.timestamp, message: event.summary ?? '训练失败' },
        ...job.logs
      ].slice(0, 5);
      const historyEntry: TrainingJobSummary = {
        modelKey: event.modelKey,
        jobId: event.jobId,
        status: 'failed',
        summary: event.summary,
        finishedAt: event.timestamp,
        metrics: event.metrics ?? {},
        datasetId: event.datasetId
      };
      return {
        ...baseSnapshot,
        activeJob: job,
        history: [historyEntry, ...baseSnapshot.history].slice(0, 10)
      };
    }

    if (event.type === 'training_job_completed') {
      job.status = event.status;
      job.logs = [
        { timestamp: event.timestamp, message: event.summary ?? '训练完成' },
        ...job.logs
      ].slice(0, 5);
      const historyEntry: TrainingJobSummary = {
        modelKey: event.modelKey,
        jobId: event.jobId,
        status: event.status,
        summary: event.summary,
        finishedAt: event.timestamp,
        metrics: event.metrics ?? {},
        datasetId: event.datasetId
      };
      return {
        ...baseSnapshot,
        activeJob: job,
        history: [historyEntry, ...baseSnapshot.history].slice(0, 10)
      };
    }

    return {
      ...baseSnapshot,
      activeJob: job
    };
  }

  function handleStartTraining(model: CatalogModel) {
    navigate(`/trend/jobs/new?model=${encodeURIComponent(model.modelKey)}`);
  }

  function handleViewDetails(model: CatalogModel) {
    navigate('/trend/experiments', { state: { focusModel: model.modelKey } });
  }

  function handleSetDefault(model: CatalogModel) {
    handleModelSelection(model.modelKey);
  }

  return (
    <div className={styles.page}>
      <div className={styles.toolbar}>
        <div className={styles.selectorCard}>
          <Heading as="h2" level="section">
            模型目录
          </Heading>
          <label className={styles.selectorLabel} htmlFor="choose-model">
            Choose model
          </label>
          <select
            id="choose-model"
            className={styles.selector}
            value={selectedModelKey}
            onChange={(event) => handleModelSelection(event.target.value)}
            disabled={catalogStatus !== 'ready' || !models.length}
          >
            {models.map((model) => (
              <option key={model.modelKey} value={model.modelKey}>
                {model.displayName}
              </option>
            ))}
          </select>
          <div className={styles.selectorActions}>
            <button
              type="button"
              className={styles.refreshButton}
              onClick={() => void loadCatalog()}
              disabled={catalogStatus === 'loading'}
            >
              {catalogStatus === 'loading' ? '刷新中…' : '刷新列表'}
            </button>
            <button
              type="button"
              className={styles.monitorButton}
              onClick={openDrawer}
              disabled={!selectedModelKey}
            >
              训练监控
            </button>
          </div>
          <Text tone="muted" className={styles.selectorHint}>
            数据来源于 model_catalog 服务，包含已支持的训练模型列表及默认配置。
          </Text>
        </div>
        <aside className={styles.contextCard} aria-label="模型上下文说明">
          <Heading as="h3" level="section">
            模型说明
          </Heading>
          {contextStatus === 'loading' ? (
            <Text tone="muted">加载模型说明…</Text>
          ) : contextStatus === 'error' ? (
            <Text className={styles.error}>{contextError}</Text>
          ) : contextualCopy ? (
            <div className={styles.contextBody}>
              <Heading as="h4" level="subsection" className={styles.contextHeadline}>
                {contextualCopy.headline}
              </Heading>
              <Text>{contextualCopy.summary}</Text>
              {contextualCopy.compatibilityNotice ? (
                <div
                  className={clsx(
                    styles.notice,
                    contextualCopy.compatibilityNotice.level === 'error'
                      ? styles.noticeError
                      : styles.noticeWarning
                  )}
                  role="alert"
                >
                  {contextualCopy.compatibilityNotice.message}
                </div>
              ) : null}
              <div className={styles.contextSections}>
                {contextualCopy.sections.map((section) => (
                  <section key={section.title}>
                    <Heading as="h5" level="subsection" className={styles.contextSectionTitle}>
                      {section.title}
                    </Heading>
                    <ul className={styles.contextList}>
                      {section.items.map((item) => (
                        <li key={item}>{item}</li>
                      ))}
                    </ul>
                  </section>
                ))}
              </div>
              {contextualCopy.updatedAt && (
                <Text tone="muted" className={styles.updatedAt}>
                  更新于 {formatTimestamp(contextualCopy.updatedAt)}
                </Text>
              )}
            </div>
          ) : (
            <Text tone="muted">选择模型以查看上下文文案。</Text>
          )}
        </aside>
      </div>

      {catalogStatus === 'error' ? (
        <PanelCard title="模型目录不可用">
          <Text className={styles.error}>{catalogError}</Text>
          <button type="button" className={styles.retryButton} onClick={() => void loadCatalog()}>
            重试
          </button>
        </PanelCard>
      ) : models.length === 0 && catalogStatus === 'ready' ? (
        <PanelCard title="暂无可用模型">
          <Text tone="muted">后端未返回支持的模型，请稍后再试。</Text>
        </PanelCard>
      ) : (
        <div className={styles.layout}>
          <nav className={styles.familyNav} aria-label="模型家族导航">
            {families.map(({ family, count }) => (
              <button
                type="button"
                key={family}
                className={clsx(styles.familyButton, selectedFamily === family && styles.familyButtonActive)}
                onClick={() => setSelectedFamily(family)}
              >
                <span className={styles.familyName}>{family}</span>
                <span className={styles.familyCount}>{count}</span>
              </button>
            ))}
          </nav>
          <div className={styles.cardsGrid}>
            {filteredModels.map((model) => (
              <PanelCard key={model.modelKey} className={styles.modelCard}>
                <header className={styles.cardHeader}>
                  <div>
                    <Heading as="h3" level="section">
                      {model.displayName}
                    </Heading>
                    <Text tone="muted">版本 {model.version}</Text>
                  </div>
                  <span
                    className={clsx(
                      styles.statusBadge,
                      model.status === 'available'
                        ? styles.statusAvailable
                        : model.status === 'maintenance'
                        ? styles.statusMaintenance
                        : styles.statusDeprecated
                    )}
                  >
                    {statusLabel(model.status)}
                  </span>
                </header>
                <dl className={styles.detailList}>
                  <div>
                    <dt>核心能力</dt>
                    <dd>{formatCapabilities(model.capabilities)}</dd>
                  </div>
                  <div>
                    <dt>默认转换器</dt>
                    <dd>{model.defaultConverter}</dd>
                  </div>
                  <div>
                    <dt>数据粒度要求</dt>
                    <dd>{model.requiredGranularity}</dd>
                  </div>
                  <div>
                    <dt>最近训练</dt>
                    <dd>{describeLatestTraining(model.latestTraining)}</dd>
                  </div>
                </dl>
                {model.compatibility?.message ? (
                  <Text
                    className={clsx(
                      styles.compatibility,
                      model.compatibility.status === 'warning' && styles.compatibilityWarning,
                      model.compatibility.status === 'blocked' && styles.compatibilityBlocked
                    )}
                  >
                    {model.compatibility.message}
                  </Text>
                ) : null}
                <div className={styles.cardActions}>
                  <button type="button" onClick={() => handleStartTraining(model)}>
                    开始训练
                  </button>
                  <button type="button" onClick={() => handleViewDetails(model)}>
                    查看详情
                  </button>
                  <button type="button" onClick={() => handleSetDefault(model)}>
                    设为默认
                  </button>
                </div>
              </PanelCard>
            ))}
          </div>
        </div>
      )}

      <TrainingMonitorDrawer
        open={drawerOpen}
        onClose={closeDrawer}
        snapshot={monitorSnapshot}
        status={monitorStatus}
        streamConnected={streamConnected}
        onRetry={() => selectedModelKey && void loadMonitor(selectedModelKey)}
      />
    </div>
  );
}

export default ModelComparison;
