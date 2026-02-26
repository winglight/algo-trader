import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import DatasetManager from './components/DatasetManager';
import TrainingJobsPanel, { DisplayJob } from './components/TrainingJobsPanel';
import ModelRegistryPanel from './components/ModelRegistryPanel';
import InferencePlayground from './components/InferencePlayground';
import FusionInsightsPanel from './components/FusionInsightsPanel';
import SourcesPanel from './components/SourcesPanel';
import IbDiagnosticsPanel from './components/IbDiagnosticsPanel';
import { newsClient } from '../../../services/api/client';
import { fetchNewsSources } from '../../../services/newsService';
import type {
  CreatedTrainingJob,
  ModelMetadata,
  NewsOverviewResponse,
  NewsSourceConfig
} from './types';
import styles from './NewsDashboard.module.css';

function NewsDashboard() {
  const [overview, setOverview] = useState<NewsOverviewResponse | null>(null);
  const [overviewError, setOverviewError] = useState<string | null>(null);
  const [trainingJobs, setTrainingJobs] = useState<DisplayJob[]>([]);
  const [sources, setSources] = useState<NewsSourceConfig[]>([]);
  const [sourcesError, setSourcesError] = useState<string | null>(null);
  const [sourcesLoading, setSourcesLoading] = useState(false);
  const timersRef = useRef<Map<string, number[]>>(new Map());

  const pendingCount = overview?.pending_training_jobs ?? 0;

  const refreshOverview = useCallback(async () => {
    try {
      const response = await newsClient.get<NewsOverviewResponse>('news/overview');
      setOverview(response);
      setOverviewError(null);
    } catch (error) {
      console.warn('Failed to load news overview', error);
      setOverviewError('Unable to load aggregated overview from /news-service/news/overview.');
    }
  }, []);

  useEffect(() => {
    void refreshOverview();
  }, [refreshOverview]);

  const refreshSources = useCallback(async () => {
    setSourcesLoading(true);
    try {
      const response = await fetchNewsSources();
      setSources(response.sources ?? []);
      setSourcesError(null);
    } catch (loadError) {
      console.warn('Failed to load news sources', loadError);
      setSourcesError('Unable to load source diagnostics from /news-service/news/sources.');
    } finally {
      setSourcesLoading(false);
    }
  }, []);

  useEffect(() => {
    void refreshSources();
  }, [refreshSources]);

  useEffect(
    () => () => {
      timersRef.current.forEach((ids) => ids.forEach((timeoutId) => window.clearTimeout(timeoutId)));
      timersRef.current.clear();
    },
    []
  );

  const upsertJobStatus = useCallback((id: string, status: DisplayJob['status']) => {
    setTrainingJobs((current) =>
      current.map((job) => (job.id === id ? { ...job, status } : job))
    );
  }, []);

  const registerJob = useCallback(
    (job: CreatedTrainingJob) => {
      const submittedAt = new Date().toISOString();
      setTrainingJobs((current) => [
        {
          ...job,
          status: 'pending',
          submittedAt
        },
        ...current
      ]);

      const activateId = window.setTimeout(() => {
        upsertJobStatus(job.id, 'active');
      }, 2500);
      const completionId = window.setTimeout(() => {
        upsertJobStatus(job.id, 'completed');
      }, 6000);
      timersRef.current.set(job.id, [activateId, completionId]);
    },
    [upsertJobStatus]
  );

  const handleJobCreated = useCallback(
    async (job: CreatedTrainingJob) => {
      registerJob(job);
      await refreshOverview();
    },
    [refreshOverview, registerJob]
  );

  const handleModelActivated = useCallback(
    async (model: ModelMetadata) => {
      setOverview((current) =>
        current
          ? {
              ...current,
              active_model: model
            }
          : { active_model: model, symbol_heat: [], top_headlines: [], recent_signals: [], pending_training_jobs: 0 }
      );
      await refreshOverview();
    },
    [refreshOverview]
  );

  const dashboardColumns = useMemo(
    () => (
      <div className={styles.columns}>
        <div className={styles.primaryColumn}>
          <DatasetManager
            onJobCreated={handleJobCreated}
            onDataMutated={refreshOverview}
            overview={overview}
          />
          <InferencePlayground overview={overview} onRefreshOverview={refreshOverview} />
        </div>
        <div className={styles.secondaryColumn}>
          <SourcesPanel
            sources={sources}
            loading={sourcesLoading}
            error={sourcesError}
            onRefresh={refreshSources}
            onSourcesUpdated={setSources}
          />
          <IbDiagnosticsPanel sources={sources} />
          <TrainingJobsPanel
            jobs={trainingJobs}
            onJobCreated={handleJobCreated}
            onDataMutated={refreshOverview}
            pendingCount={pendingCount}
          />
          <ModelRegistryPanel
            activeModel={overview?.active_model ?? null}
            onModelActivated={handleModelActivated}
            onRegistryMutated={refreshOverview}
          />
          <FusionInsightsPanel overview={overview} />
        </div>
      </div>
    ),
    [
      handleJobCreated,
      handleModelActivated,
      overview,
      pendingCount,
      refreshOverview,
      refreshSources,
      sources,
      sourcesError,
      sourcesLoading,
      trainingJobs
    ]
  );

  return (
    <div className={styles.dashboard}>
      {overviewError ? <p className={styles.error}>{overviewError}</p> : null}
      {dashboardColumns}
    </div>
  );
}

export default NewsDashboard;
