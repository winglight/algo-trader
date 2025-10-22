import { useCallback, useEffect, useMemo, useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import LoadingIndicator from '@components/layout/LoadingIndicator';
import RouteError from '@components/layout/RouteError';
import OptimizerPlanDetail from '@features/optimizerPlans/OptimizerPlanDetail';
import OptimizerPlanReportsModal from '@features/optimizerPlans/OptimizerPlanReportsModal';
import type { OptimizerPlanDetailReportView } from '@features/optimizerPlans/types';
import { buildOptimizerPlanReportViews } from '@features/optimizerPlans/selectors';
import OptimizerJobList from '@features/optimizer/components/OptimizerJobList';
import OptimizerJobDetail from '@features/optimizer/components/OptimizerJobDetail';
import useOptimizerJobsSync from '@features/optimizer/hooks/useOptimizerJobsSync';
import PageHeader from './components/PageHeader';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import isDemoModeEnabled from '@utils/demoMode';
import { isPublicSessionToken } from '@store/publicSession';
import {
  loadOptimizerPlans,
  loadOptimizerPlanReports,
  loadOptimizerPlanCombinationAggregates,
  runOptimizerPlanThunk,
  startOptimizerPlanThunk,
  stopOptimizerPlanThunk,
  stopOptimizerTaskThunk,
  deleteOptimizerPlanThunk
} from '@store/thunks/optimizerPlans';
import {
  deleteOptimizerJobThunk,
  loadOptimizerJobs,
  loadOptimizerDomCoverage,
  loadOptimizerJobResult,
  refreshOptimizerJob
} from '@store/thunks/optimizer';
import { selectOptimizerJob } from '@store/slices/optimizerSlice';
import styles from './PageLayout.module.css';

function OptimizerPlanDetailPage() {
  useOptimizerJobsSync();
  const { planId } = useParams<{ planId: string }>();
  const dispatch = useAppDispatch();
  const navigate = useNavigate();

  const token = useAppSelector((state) => state.auth.token);
  const publicSession = isPublicSessionToken(token);
  const demoMode = isDemoModeEnabled() || publicSession;
  const plans = useAppSelector((state) => state.optimizerPlans.plans);
  const status = useAppSelector((state) => state.optimizerPlans.status);
  const error = useAppSelector((state) => state.optimizerPlans.error);
  const reports = useAppSelector((state) => (planId ? state.optimizerPlans.reports[planId] ?? [] : []));
  const reportsStatus = useAppSelector((state) => state.optimizerPlans.reportsStatus);
  const runStatus = useAppSelector((state) => state.optimizerPlans.runStatus);
  const stopTaskStatus = useAppSelector((state) => state.optimizerPlans.stopTaskStatus);
  const combinationAggregates = useAppSelector((state) =>
    planId ? state.optimizerPlans.combinationAggregates[planId] ?? null : null
  );
  const combinationAggregatesStatus = useAppSelector((state) =>
    planId ? state.optimizerPlans.combinationAggregatesStatus[planId] ?? 'idle' : 'idle'
  );
  const combinationAggregatesError = useAppSelector((state) =>
    planId ? state.optimizerPlans.combinationAggregatesError[planId] : undefined
  );
  const jobs = useAppSelector((state) => state.optimizer.jobs);
  const fallbackMode = useAppSelector((state) => state.optimizer.fallbackMode);
  const domCoverage = useAppSelector((state) => state.optimizer.domCoverage);
  const domCoverageStatus = useAppSelector((state) => state.optimizer.domCoverageStatus);
  const domCoverageError = useAppSelector((state) => state.optimizer.domCoverageError);
  const jobDeletionStatus = useAppSelector((state) => state.optimizer.jobDeletionStatus);
  const jobDeletionError = useAppSelector((state) => state.optimizer.jobDeletionError);
  const selectedJobId = useAppSelector((state) => state.optimizer.selectedJobId);
  const [reportsModalOpen, setReportsModalOpen] = useState(false);

  const reportViews = useMemo<OptimizerPlanDetailReportView[]>(
    () => buildOptimizerPlanReportViews(reports, jobs),
    [jobs, reports]
  );

  const planJobs = useMemo(
    () => jobs.filter((job) => job.planId === planId),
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
    if (status === 'idle' && (token || demoMode)) {
      void dispatch(loadOptimizerPlans());
    }
  }, [demoMode, dispatch, status, token]);

  useEffect(() => {
    if (planId) {
      void dispatch(loadOptimizerPlanReports({ planId }));
    }
  }, [dispatch, planId]);

  useEffect(() => {
    if (planId) {
      void dispatch(loadOptimizerPlanCombinationAggregates({ planId }));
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
  const combinationRefreshKey = useMemo(
    () =>
      reports
        .map((report) => `${report.taskId}:${report.completedAt ?? ''}:${report.state}`)
        .join('|'),
    [reports]
  );

  useEffect(() => {
    if (!planId || reports.length === 0) {
      return;
    }
    if (!reports.some((report) => report.completedAt)) {
      return;
    }
    void dispatch(loadOptimizerPlanCombinationAggregates({ planId }));
  }, [dispatch, planId, combinationRefreshKey, reports.length]);

  if (!planId) {
    return <RouteError status={400} message="缺少计划 ID" />;
  }

  if ((status === 'loading' && plans.length === 0) || (status === 'idle' && !token && !demoMode)) {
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
        reportViews={reportViews}
        reportsStatus={reportsStatus}
        runStatus={runStatus}
        stopTaskStatus={stopTaskStatus}
        combinationAggregates={combinationAggregates}
        combinationAggregatesStatus={combinationAggregatesStatus}
        combinationAggregatesError={combinationAggregatesError}
        onRefreshReports={() => dispatch(loadOptimizerPlanReports({ planId }))}
        onRefreshCombinationAggregates={(options) => {
          void dispatch(
            loadOptimizerPlanCombinationAggregates({
              planId,
              ...(options ?? {})
            })
          );
        }}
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
        reportViews={reportViews}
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
          onDelete={(jobId) => {
            void dispatch(deleteOptimizerJobThunk({ jobId }));
          }}
          deletionStatus={jobDeletionStatus}
          deletionError={jobDeletionError}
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
