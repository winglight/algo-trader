import { useCallback, useEffect, useMemo, useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import LoadingIndicator from '@components/layout/LoadingIndicator';
import RouteError from '@components/layout/RouteError';
import OptimizerPlanDetail from '@features/optimizerPlans/OptimizerPlanDetail';
import OptimizerPlanReportsModal from '@features/optimizerPlans/OptimizerPlanReportsModal';
import OptimizerJobList from '@features/optimizer/components/OptimizerJobList';
import OptimizerJobDetail from '@features/optimizer/components/OptimizerJobDetail';
import type { OptimizerJobItem } from '@features/optimizer/types';
import useOptimizerJobsSync from '@features/optimizer/hooks/useOptimizerJobsSync';
import PageHeader from './components/PageHeader';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import {
  loadOptimizerPlans,
  loadOptimizerPlanReports,
  runOptimizerPlanThunk,
  startOptimizerPlanThunk,
  stopOptimizerPlanThunk,
  stopOptimizerTaskThunk,
  deleteOptimizerPlanThunk
} from '@store/thunks/optimizerPlans';
import {
  loadOptimizerJobs,
  loadOptimizerDomCoverage,
  loadOptimizerJobResult,
  refreshOptimizerJob
} from '@store/thunks/optimizer';
import { selectOptimizerJob } from '@store/slices/optimizerSlice';
import styles from './PageLayout.module.css';

const extractPlanId = (metadata: Record<string, unknown> | null | undefined): string | null => {
  if (!metadata) {
    return null;
  }
  const direct = metadata.planId ?? metadata.plan_id;
  if (typeof direct === 'string' && direct.trim()) {
    return direct.trim();
  }
  const nestedPlan = metadata.plan;
  if (nestedPlan && typeof nestedPlan === 'object') {
    const nestedId = (nestedPlan as { id?: unknown }).id;
    if (typeof nestedId === 'string' && nestedId.trim()) {
      return nestedId.trim();
    }
  }
  return null;
};

const isJobFromPlan = (job: OptimizerJobItem, planId: string | undefined): boolean => {
  if (!planId) {
    return false;
  }
  if (job.planId === planId) {
    return true;
  }
  const resolved = extractPlanId(job.metadata);
  return resolved === planId;
};

function OptimizerPlanDetailPage() {
  useOptimizerJobsSync();
  const { planId } = useParams<{ planId: string }>();
  const dispatch = useAppDispatch();
  const navigate = useNavigate();

  const token = useAppSelector((state) => state.auth.token);
  const plans = useAppSelector((state) => state.optimizerPlans.plans);
  const status = useAppSelector((state) => state.optimizerPlans.status);
  const error = useAppSelector((state) => state.optimizerPlans.error);
  const reports = useAppSelector((state) => (planId ? state.optimizerPlans.reports[planId] ?? [] : []));
  const reportsStatus = useAppSelector((state) => state.optimizerPlans.reportsStatus);
  const runStatus = useAppSelector((state) => state.optimizerPlans.runStatus);
  const stopTaskStatus = useAppSelector((state) => state.optimizerPlans.stopTaskStatus);
  const jobs = useAppSelector((state) => state.optimizer.jobs);
  const fallbackMode = useAppSelector((state) => state.optimizer.fallbackMode);
  const domCoverage = useAppSelector((state) => state.optimizer.domCoverage);
  const domCoverageStatus = useAppSelector((state) => state.optimizer.domCoverageStatus);
  const domCoverageError = useAppSelector((state) => state.optimizer.domCoverageError);
  const selectedJobId = useAppSelector((state) => state.optimizer.selectedJobId);
  const [reportsModalOpen, setReportsModalOpen] = useState(false);

  const planJobs = useMemo(
    () => jobs.filter((job) => isJobFromPlan(job, planId)),
    [jobs, planId]
  );
  const selectedJob = useMemo(
    () => planJobs.find((job) => job.id === selectedJobId) ?? null,
    [planJobs, selectedJobId]
  );
  const selectedJobIdForEffect = selectedJob?.id ?? null;
  const selectedJobUpdatedAt = selectedJob?.updatedAt ?? null;
  const reloadDomCoverage = useCallback(
    (jobId: string) => dispatch(loadOptimizerDomCoverage({ jobId })),
    [dispatch]
  );
  const reloadDomCoverageForSelectedJob = selectedJob
    ? () => reloadDomCoverage(selectedJob.id)
    : undefined;
  const refreshSelectedJob = selectedJob
    ? () => dispatch(refreshOptimizerJob({ jobId: selectedJob.id }))
    : undefined;
  const loadSelectedJobResult = selectedJob
    ? () => dispatch(loadOptimizerJobResult({ jobId: selectedJob.id }))
    : undefined;

  useEffect(() => {
    if (status === 'idle' && token) {
      void dispatch(loadOptimizerPlans());
    }
  }, [dispatch, status, token]);

  useEffect(() => {
    if (planId) {
      void dispatch(loadOptimizerPlanReports({ planId }));
    }
  }, [dispatch, planId]);

  useEffect(() => {
    if (planJobs.length === 0) {
      if (selectedJobId) {
        dispatch(selectOptimizerJob(null));
      }
      return;
    }
    if (!selectedJob) {
      dispatch(selectOptimizerJob(planJobs[0].id));
    }
  }, [dispatch, planJobs, selectedJob, selectedJobId]);

  useEffect(() => {
    if (!selectedJobIdForEffect) {
      return;
    }
    void reloadDomCoverage(selectedJobIdForEffect);
  }, [reloadDomCoverage, selectedJobIdForEffect, selectedJobUpdatedAt]);

  const plan = plans.find((item) => item.id === planId) ?? null;

  if (!planId) {
    return <RouteError status={400} message="缺少计划 ID" />;
  }

  if ((status === 'loading' && plans.length === 0) || (status === 'idle' && !token)) {
    return <LoadingIndicator message="正在加载优化计划详情..." />;
  }

  if (status === 'failed') {
    return <RouteError status={500} message={error ?? '加载优化计划失败'} />;
  }

  if (!plan) {
    return <RouteError status={404} message="未找到指定的优化计划" />;
  }

  return (
    <div className={styles.page}>
      <PageHeader
        title={`计划详情：${plan.name}`}
        description="查看计划执行历史，计划运行后任务会自动生成并实时更新状态。"
        actions={[
          {
            label: '返回列表',
            variant: 'outline',
            onClick: () => navigate('/optimizer/plans')
          },
          {
            label: '刷新任务',
            variant: 'outline',
            onClick: () => dispatch(loadOptimizerJobs())
          },
          {
            label: '编辑计划',
            variant: 'primary',
            onClick: () => navigate(`/optimizer/plans/${plan.id}/edit`)
          }
        ]}
      />

      <OptimizerPlanDetail
        plan={plan}
        reports={reports}
        reportsStatus={reportsStatus}
        runStatus={runStatus}
        stopTaskStatus={stopTaskStatus}
        onRefreshReports={() => dispatch(loadOptimizerPlanReports({ planId }))}
        onViewReports={() => setReportsModalOpen(true)}
        onRun={() => dispatch(runOptimizerPlanThunk({ planId }))}
        onStopTask={(taskId) => {
          void dispatch(stopOptimizerTaskThunk({ planId, taskId }));
        }}
        onStart={() => dispatch(startOptimizerPlanThunk({ planId }))}
        onStop={() => dispatch(stopOptimizerPlanThunk({ planId }))}
        onDelete={() => {
          void dispatch(deleteOptimizerPlanThunk({ planId })).unwrap().then(() => {
            navigate('/optimizer/plans');
          });
        }}
        onEdit={() => navigate(`/optimizer/plans/${plan.id}/edit`)}
      />

      <OptimizerPlanReportsModal
        open={reportsModalOpen}
        onClose={() => setReportsModalOpen(false)}
        plan={plan}
        reports={reports}
        reportsStatus={reportsStatus}
        onRefresh={() => dispatch(loadOptimizerPlanReports({ planId }))}
      />

      <div className={styles.gridTwoColumn}>
        <OptimizerJobList
          jobs={planJobs}
          selectedId={selectedJob?.id ?? null}
          fallbackMode={fallbackMode}
          domCoverage={domCoverage}
          domCoverageStatus={domCoverageStatus}
          domCoverageError={domCoverageError}
          onReloadDomCoverage={reloadDomCoverageForSelectedJob}
          showDomCoverage={fallbackMode === 'websocket'}
          onSelect={(jobId) => dispatch(selectOptimizerJob(jobId))}
        />
        <OptimizerJobDetail
          job={selectedJob}
          domCoverage={domCoverage}
          domCoverageStatus={domCoverageStatus}
          domCoverageError={domCoverageError}
          onReloadDomCoverage={reloadDomCoverageForSelectedJob}
          onRefresh={refreshSelectedJob}
          onLoadResult={loadSelectedJobResult}
        />
      </div>
    </div>
  );
}

export default OptimizerPlanDetailPage;
