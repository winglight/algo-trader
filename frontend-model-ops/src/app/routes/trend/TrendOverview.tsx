import { useEffect, useMemo, useState } from 'react';
import { PanelCard, Heading, Text } from '@ui-kit';
import { useAppDispatch, useAppSelector } from '../../../store/hooks';
import { modelOpsClient } from '../../../services/api/client';
import { setJobs, type JobSummary } from '../../../store/slices/jobsSlice';
import { setRegistry, type ModelRegistryEntry } from '../../../store/slices/registrySlice';
import styles from './TrendOverview.module.css';

interface ActiveModelPayload {
  model_name?: string;
  version?: string;
  activated_at?: string | null;
  reason?: string | null;
  metrics?: Record<string, number> | null;
}

interface OverviewResponse {
  model_name?: string;
  active_model?: ActiveModelPayload | null;
}

interface ModelVersionSummary {
  version: string;
  metrics: Record<string, number>;
  job_id?: string | null;
  metadata?: Record<string, unknown> | null;
}

interface ModelVersionResponse {
  versions: ModelVersionSummary[];
}

interface ActiveModelState {
  modelName: string;
  version: string;
  activatedAt?: string | null;
  reason?: string | null;
  metrics: Record<string, number>;
}

function TrendOverview() {
  const dispatch = useAppDispatch();
  const jobs = useAppSelector((state) => state.jobs.items.slice(0, 5));
  const registry = useAppSelector((state) => state.registry.entries.slice(0, 5));
  const [activeModel, setActiveModel] = useState<ActiveModelState | null>(null);
  const [modelName, setModelName] = useState<string>('');
  const [modelVersions, setModelVersions] = useState<ModelVersionSummary[]>([]);
  const [versionsError, setVersionsError] = useState<string | null>(null);
  const [versionsLoading, setVersionsLoading] = useState(false);
  const [actionVersion, setActionVersion] = useState<{ version: string; action: 'activate' | 'rollback' } | null>(
    null
  );

  useEffect(() => {
    async function hydrate() {
      try {
        const [jobsResponse, registryResponse, overviewResponse] = await Promise.all([
          modelOpsClient.get<{ jobs: JobSummary[] }>('jobs'),
          modelOpsClient.get<{ registry: ModelRegistryEntry[] }>('registry'),
          modelOpsClient.get<OverviewResponse>('overview')
        ]);
        if (jobsResponse?.jobs) {
          dispatch(setJobs(jobsResponse.jobs));
        }
        if (registryResponse?.registry) {
          dispatch(setRegistry(registryResponse.registry));
        }
        const activePayload = overviewResponse?.active_model ?? null;
        const resolvedModelName =
          overviewResponse?.model_name ?? activePayload?.model_name ?? modelName ?? 'trend-probability';
        setModelName(resolvedModelName);
        if (activePayload?.version) {
          setActiveModel({
            modelName: resolvedModelName,
            version: activePayload.version,
            activatedAt: activePayload.activated_at ?? null,
            reason: activePayload.reason ?? null,
            metrics: activePayload.metrics ?? {}
          });
        } else {
          setActiveModel(null);
        }
      } catch (error) {
        console.warn('Failed to load model-ops data', error);
      }
    }

    if (!jobs.length || !registry.length || !modelName) {
      void hydrate();
    }
  }, [dispatch, jobs.length, modelName, registry.length]);

  useEffect(() => {
    if (!modelName) {
      return;
    }
    let cancelled = false;
    async function loadVersions() {
      setVersionsLoading(true);
      try {
        const response = await modelOpsClient.get<ModelVersionResponse>(
          `models/${encodeURIComponent(modelName)}/versions`
        );
        if (!cancelled) {
          setModelVersions(response.versions ?? []);
          setVersionsError(null);
        }
      } catch (error) {
        console.warn('Failed to load model versions', error);
        if (!cancelled) {
          setModelVersions([]);
          setVersionsError('无法加载模型版本列表。');
        }
      } finally {
        if (!cancelled) {
          setVersionsLoading(false);
        }
      }
    }
    void loadVersions();
    return () => {
      cancelled = true;
    };
  }, [modelName]);

  const activeVersion = activeModel?.version ?? null;

  const versionSummaries = useMemo(
    () =>
      modelVersions.map((entry) => ({
        ...entry,
        metricSummary: Object.entries(entry.metrics ?? {})
          .map(([key, value]) => `${key}: ${value.toFixed(4)}`)
          .join(' · ')
      })),
    [modelVersions]
  );

  async function handleModelAction(version: string, action: 'activate' | 'rollback') {
    setActionVersion({ version, action });
    try {
      await modelOpsClient.post(`models/${encodeURIComponent(version)}/${action}`, {
        reason: action === 'rollback' ? 'rollback via trend overview' : 'activate via trend overview'
      });
    } catch (error) {
      console.error(`Failed to ${action} model`, error);
      try {
        await modelOpsClient.post(`models/${encodeURIComponent(modelName)}/${encodeURIComponent(version)}/${action}`, {
          reason: action === 'rollback' ? 'rollback via trend overview' : 'activate via trend overview'
        });
      } catch (fallbackError) {
        console.error(`Fallback ${action} request failed`, fallbackError);
      }
    } finally {
      try {
        const overview = await modelOpsClient.get<OverviewResponse>('overview');
        const activePayload = overview?.active_model ?? null;
        const resolvedModelName =
          overview?.model_name ?? activePayload?.model_name ?? modelName ?? 'trend-probability';
        setModelName(resolvedModelName);
        if (activePayload?.version) {
          setActiveModel({
            modelName: resolvedModelName,
            version: activePayload.version,
            activatedAt: activePayload.activated_at ?? null,
            reason: activePayload.reason ?? null,
            metrics: activePayload.metrics ?? {}
          });
        } else {
          setActiveModel(null);
        }
        const versions = await modelOpsClient.get<ModelVersionResponse>(
          `models/${encodeURIComponent(resolvedModelName)}/versions`
        );
        setModelVersions(versions.versions ?? []);
      } catch (refreshError) {
        console.warn('Failed to refresh model data after action', refreshError);
      }
      setActionVersion(null);
    }
  }

  return (
    <div className={styles.grid}>
      <PanelCard title="Latest Jobs">
        {jobs.length ? (
          jobs.map((job) => (
            <div key={job.id} className={styles.jobRow}>
              <Heading as="h3" level="subsection">
                {job.name}
              </Heading>
              <Text tone="muted">{job.status}</Text>
            </div>
          ))
        ) : (
          <Text tone="muted">No jobs yet. Ingesting signals...</Text>
        )}
      </PanelCard>
      <PanelCard title="Registry Overview">
        {registry.length ? (
          registry.map((entry) => (
            <div key={entry.id} className={styles.registryRow}>
              <Heading as="h3" level="subsection">
                {entry.name}
              </Heading>
              <Text tone="muted">v{entry.version}</Text>
            </div>
          ))
        ) : (
          <Text tone="muted">Connect to the registry service to view models.</Text>
        )}
      </PanelCard>
      <PanelCard title="Active model">
        {activeModel ? (
          <div className={styles.activeModelCard}>
            <div className={styles.activeModelHeader}>
              <Heading as="h3" level="subsection">
                {activeModel.modelName}
              </Heading>
              <span className={styles.activeBadge}>Active</span>
            </div>
            <Text tone="muted">版本：{activeModel.version}</Text>
            <Text tone="muted">
              激活时间：{activeModel.activatedAt ? new Date(activeModel.activatedAt).toLocaleString() : '—'}
            </Text>
            {activeModel.reason ? <Text tone="muted">原因：{activeModel.reason}</Text> : null}
            {Object.keys(activeModel.metrics).length ? (
              <div className={styles.metricList}>
                {Object.entries(activeModel.metrics).map(([key, value]) => (
                  <div key={key} className={styles.metricItem}>
                    <span>{key}</span>
                    <strong>{value.toFixed(4)}</strong>
                  </div>
                ))}
              </div>
            ) : (
              <Text tone="muted">暂无激活模型指标。</Text>
            )}
          </div>
        ) : (
          <Text tone="muted">尚未检测到激活模型。</Text>
        )}
      </PanelCard>
      <PanelCard title="Model versions">
        {versionsLoading ? (
          <Text tone="muted">正在加载模型版本…</Text>
        ) : versionsError ? (
          <Text tone="muted">{versionsError}</Text>
        ) : versionSummaries.length ? (
          <div className={styles.versionList}>
            {versionSummaries.map((entry) => (
              <div key={entry.version} className={styles.versionRow}>
                <div>
                  <Heading as="h3" level="subsection">
                    {entry.version}
                  </Heading>
                  <Text tone="muted">{entry.metricSummary || '暂无指标'}</Text>
                </div>
                <div className={styles.versionActions}>
                  {activeVersion === entry.version ? (
                    <span className={styles.activeBadge}>当前</span>
                  ) : (
                    <button
                      type="button"
                      className={styles.primaryButton}
                      onClick={() => handleModelAction(entry.version, 'activate')}
                      disabled={actionVersion?.version === entry.version}
                    >
                      {actionVersion?.version === entry.version ? '上线中…' : '上线'}
                    </button>
                  )}
                  <button
                    type="button"
                    className={styles.secondaryButton}
                    onClick={() => handleModelAction(entry.version, 'rollback')}
                    disabled={actionVersion?.version === entry.version}
                  >
                    {actionVersion?.version === entry.version ? '回滚中…' : '回滚'}
                  </button>
                </div>
              </div>
            ))}
          </div>
        ) : (
          <Text tone="muted">暂无版本记录。</Text>
        )}
      </PanelCard>
    </div>
  );
}

export default TrendOverview;
