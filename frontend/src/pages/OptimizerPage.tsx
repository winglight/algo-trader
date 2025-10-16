import { useEffect, useMemo, useRef } from 'react';
import { useNavigate } from 'react-router-dom';
import { useStore } from 'react-redux';
import LoadingIndicator from '@components/layout/LoadingIndicator';
import RouteError from '@components/layout/RouteError';
import OptimizerJobDetail from '@features/optimizer/components/OptimizerJobDetail';
import OptimizerJobForm from '@features/optimizer/components/OptimizerJobForm';
import OptimizerJobList from '@features/optimizer/components/OptimizerJobList';
import type { RootState } from '@store/index';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import {
  loadOptimizerJobResult,
  loadOptimizerDomCoverage,
  loadOptimizerJobs,
  refreshOptimizerJob,
  submitOptimizerJob
} from '@store/thunks/optimizer';
import { selectOptimizerJob } from '@store/slices/optimizerSlice';
import { OptimizerRealtimeClient } from '@services/optimizerRealtime';
import PageHeader from './components/PageHeader';
import styles from './PageLayout.module.css';

function OptimizerPage() {
  const dispatch = useAppDispatch();
  const store = useStore<RootState>();
  const navigate = useNavigate();

  const jobs = useAppSelector((state) => state.optimizer.jobs);
  const status = useAppSelector((state) => state.optimizer.status);
  const error = useAppSelector((state) => state.optimizer.error);
  const selectedId = useAppSelector((state) => state.optimizer.selectedJobId);
  const fallbackMode = useAppSelector((state) => state.optimizer.fallbackMode);
  const submissionStatus = useAppSelector((state) => state.optimizer.submissionStatus);
  const submissionError = useAppSelector((state) => state.optimizer.submissionError);
  const domCoverage = useAppSelector((state) => state.optimizer.domCoverage);
  const domCoverageStatus = useAppSelector((state) => state.optimizer.domCoverageStatus);
  const domCoverageError = useAppSelector((state) => state.optimizer.domCoverageError);
  const token = useAppSelector((state) => state.auth.token);

  const realtimeRef = useRef<OptimizerRealtimeClient | null>(null);

  useEffect(() => {
    if (status === 'idle' && token) {
      void dispatch(loadOptimizerJobs());
    }
  }, [dispatch, status, token]);

  useEffect(() => {
    if (jobs.length > 0 && !selectedId) {
      dispatch(selectOptimizerJob(jobs[0].id));
    }
  }, [dispatch, jobs, selectedId]);

  useEffect(() => {
    const client = new OptimizerRealtimeClient({
      dispatch,
      tokenProvider: () => store.getState().auth.token
    });
    realtimeRef.current = client;
    void client.connect();
    return () => {
      realtimeRef.current = null;
      void client.disconnect();
    };
  }, [dispatch, store]);

  const selectedJob = useMemo(
    () => jobs.find((job) => job.id === selectedId) ?? null,
    [jobs, selectedId]
  );

  useEffect(() => {
    if (selectedJob) {
      void dispatch(loadOptimizerDomCoverage({ jobId: selectedJob.id }));
    }
  }, [dispatch, selectedJob?.id, selectedJob?.updatedAt]);

  if ((status === 'loading' && jobs.length === 0) || (status === 'idle' && !token)) {
    return <LoadingIndicator message="正在加载优化任务..." />;
  }

  if (status === 'failed') {
    return <RouteError status={500} message={error ?? '加载优化任务失败'} />;
  }

  return (
    <div className={styles.page}>
      <PageHeader
        title="策略优化中心"
        description="提交、跟踪与查看策略优化任务的进度与结果，支持实时推送与回退轮询。"
        actions={[
          {
            label: '刷新列表',
            variant: 'primary',
            onClick: () => {
              void dispatch(loadOptimizerJobs());
            }
          },
          {
            label: '刷新选中任务',
            variant: 'outline',
            disabled: !selectedId,
            onClick: () => {
              if (selectedId) {
                void dispatch(refreshOptimizerJob({ jobId: selectedId }));
              }
            }
          },
          {
            label: '计划管理',
            variant: 'outline',
            onClick: () => navigate('/optimizer/plans')
          }
        ]}
      />

      <div className={styles.gridSingleColumn}>
        <OptimizerJobForm
          submissionStatus={submissionStatus}
          submissionError={submissionError}
          onSubmit={async (params) => {
            await dispatch(submitOptimizerJob(params));
            void dispatch(loadOptimizerJobs());
          }}
        />
      </div>

      <div className={styles.gridTwoColumn}>
        <OptimizerJobList
          jobs={jobs}
          selectedId={selectedId}
          fallbackMode={fallbackMode}
          domCoverage={domCoverage}
          domCoverageStatus={domCoverageStatus}
          domCoverageError={domCoverageError}
          onReloadDomCoverage={
            selectedId ? () => dispatch(loadOptimizerDomCoverage({ jobId: selectedId })) : undefined
          }
          onSelect={(jobId) => {
            dispatch(selectOptimizerJob(jobId));
          }}
        />
        <OptimizerJobDetail
          job={selectedJob}
          domCoverage={domCoverage}
          domCoverageStatus={domCoverageStatus}
          domCoverageError={domCoverageError}
          onReloadDomCoverage={
            selectedId ? () => dispatch(loadOptimizerDomCoverage({ jobId: selectedId })) : undefined
          }
          onRefresh={selectedId ? () => dispatch(refreshOptimizerJob({ jobId: selectedId })) : undefined}
          onLoadResult={selectedId ? () => dispatch(loadOptimizerJobResult({ jobId: selectedId })) : undefined}
        />
      </div>
    </div>
  );
}

export default OptimizerPage;
