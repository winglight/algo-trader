import { useCallback, useEffect, useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import LoadingIndicator from '@components/layout/LoadingIndicator';
import RouteError from '@components/layout/RouteError';
import OptimizerPlanList from '@features/optimizerPlans/OptimizerPlanList';
import OptimizerPlanDetail from '@features/optimizerPlans/OptimizerPlanDetail';
import OptimizerPlanReportsModal from '@features/optimizerPlans/OptimizerPlanReportsModal';
import type { OptimizerPlanDetailReportView } from '@features/optimizerPlans/types';
import { buildOptimizerPlanReportViews } from '@features/optimizerPlans/selectors';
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
import { selectOptimizerPlan } from '@store/slices/optimizerPlansSlice';
import styles from './PageLayout.module.css';

function OptimizerPlansPage() {
  useOptimizerJobsSync();
  const dispatch = useAppDispatch();
  const navigate = useNavigate();

  const token = useAppSelector((state) => state.auth.token);
  const publicSession = isPublicSessionToken(token);
  const demoMode = isDemoModeEnabled() || publicSession;
  const plans = useAppSelector((state) => state.optimizerPlans.plans);
  const status = useAppSelector((state) => state.optimizerPlans.status);
  const error = useAppSelector((state) => state.optimizerPlans.error);
  const selectedId = useAppSelector((state) => state.optimizerPlans.selectedPlanId);
  const reportsMap = useAppSelector((state) => state.optimizerPlans.reports);
  const reportsStatus = useAppSelector((state) => state.optimizerPlans.reportsStatus);
  const runStatus = useAppSelector((state) => state.optimizerPlans.runStatus);
  const stopTaskStatus = useAppSelector((state) => state.optimizerPlans.stopTaskStatus);
  const jobs = useAppSelector((state) => state.optimizer.jobs);
  const combinationAggregatesMap = useAppSelector(
    (state) => state.optimizerPlans.combinationAggregates
  );
  const combinationAggregatesStatusMap = useAppSelector(
    (state) => state.optimizerPlans.combinationAggregatesStatus
  );
  const combinationAggregatesErrorMap = useAppSelector(
    (state) => state.optimizerPlans.combinationAggregatesError
  );
  const [reportsModalOpen, setReportsModalOpen] = useState(false);

  useEffect(() => {
    if (status === 'idle' && (token || demoMode)) {
      void dispatch(loadOptimizerPlans());
    }
  }, [demoMode, dispatch, status, token]);

  const selectedPlan = plans.find((plan) => plan.id === selectedId) ?? null;
  const reports = selectedId ? reportsMap[selectedId] ?? [] : [];
  const reportViews = useMemo<OptimizerPlanDetailReportView[]>(
    () => buildOptimizerPlanReportViews(reports, jobs),
    [jobs, reports]
  );
  const combinationAggregates = selectedId ? combinationAggregatesMap[selectedId] ?? null : null;
  const combinationAggregatesStatus = selectedId
    ? combinationAggregatesStatusMap[selectedId] ?? 'idle'
    : 'idle';
  const combinationAggregatesError = selectedId
    ? combinationAggregatesErrorMap[selectedId]
    : undefined;

  useEffect(() => {
    setReportsModalOpen(false);
  }, [selectedId]);

  const handleRefreshReports = useCallback(async () => {
    if (!selectedId) {
      return;
    }
    await dispatch(loadOptimizerPlanReports({ planId: selectedId }));
    await dispatch(loadOptimizerPlanCombinationAggregates({ planId: selectedId }));
  }, [dispatch, selectedId]);

  useEffect(() => {
    if (selectedId) {
      void dispatch(loadOptimizerPlanReports({ planId: selectedId }));
      void dispatch(loadOptimizerPlanCombinationAggregates({ planId: selectedId }));
    }
  }, [dispatch, selectedId]);

  if ((status === 'loading' && plans.length === 0) || (status === 'idle' && !token && !demoMode)) {
    return <LoadingIndicator message="正在加载优化计划..." />;
  }

  if (status === 'failed') {
    return <RouteError status={500} message={error ?? '加载优化计划失败'} />;
  }

  return (
    <div className={styles.page}>
      <PageHeader
        title="优化计划管理"
        description="创建与维护定期执行的优化计划，系统会自动生成任务并同步更新执行状态。"
        actions={[
          {
            label: '新建计划',
            variant: 'primary',
            onClick: () => navigate('/optimizer/plans/new')
          },
          {
            label: '参数组横评',
            variant: 'outline',
            onClick: () => navigate('/optimizer/compare')
          }
        ]}
      />

      <div className={styles.gridTwoColumn}>
        <OptimizerPlanList
          plans={plans}
          selectedId={selectedId}
          onSelect={(planId) => dispatch(selectOptimizerPlan(planId))}
          onCreate={() => navigate('/optimizer/plans/new')}
        />
        <OptimizerPlanDetail
          plan={selectedPlan}
          reportViews={reportViews}
          reportsStatus={reportsStatus}
          runStatus={runStatus}
          stopTaskStatus={stopTaskStatus}
          combinationAggregates={combinationAggregates}
          combinationAggregatesStatus={combinationAggregatesStatus}
          combinationAggregatesError={combinationAggregatesError}
          onRefreshReports={selectedId ? () => { void handleRefreshReports(); } : undefined}
          onRefreshCombinationAggregates={
            selectedId
              ? (options) => {
                  void dispatch(
                    loadOptimizerPlanCombinationAggregates({
                      planId: selectedId,
                      ...(options ?? {})
                    })
                  );
                }
              : undefined
          }
          onViewReports={selectedId ? () => setReportsModalOpen(true) : undefined}
          onRun={selectedId ? () => dispatch(runOptimizerPlanThunk({ planId: selectedId })) : undefined}
          onStopTask={
            selectedId
              ? (taskId) => {
                  void dispatch(stopOptimizerTaskThunk({ planId: selectedId, taskId }));
                }
              : undefined
          }
          onStart={selectedId ? () => dispatch(startOptimizerPlanThunk({ planId: selectedId })) : undefined}
          onStop={selectedId ? () => dispatch(stopOptimizerPlanThunk({ planId: selectedId })) : undefined}
          onDelete={
            selectedId
              ? () => {
                  void dispatch(deleteOptimizerPlanThunk({ planId: selectedId }));
                }
              : undefined
          }
          onEdit={selectedId ? () => navigate(`/optimizer/plans/${selectedId}/edit`) : undefined}
        />
        {selectedPlan ? (
          <OptimizerPlanReportsModal
            open={reportsModalOpen}
            onClose={() => setReportsModalOpen(false)}
            plan={selectedPlan}
            reportViews={reportViews}
            reportsStatus={reportsStatus}
            onRefresh={handleRefreshReports}
          />
        ) : null}
      </div>
    </div>
  );
}

export default OptimizerPlansPage;
