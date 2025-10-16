import { useEffect } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import LoadingIndicator from '@components/layout/LoadingIndicator';
import RouteError from '@components/layout/RouteError';
import OptimizerPlanDetail from '@features/optimizerPlans/OptimizerPlanDetail';
import PageHeader from './components/PageHeader';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import {
  loadOptimizerPlans,
  loadOptimizerPlanReports,
  runOptimizerPlanThunk,
  startOptimizerPlanThunk,
  stopOptimizerPlanThunk,
  deleteOptimizerPlanThunk
} from '@store/thunks/optimizerPlans';
import styles from './PageLayout.module.css';

function OptimizerPlanDetailPage() {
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
        description="查看计划执行历史并直接触发优化运行。"
        actions={[
          {
            label: '返回列表',
            variant: 'outline',
            onClick: () => navigate('/optimizer/plans')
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
        onRefreshReports={() => dispatch(loadOptimizerPlanReports({ planId }))}
        onRun={() => dispatch(runOptimizerPlanThunk({ planId }))}
        onStart={() => dispatch(startOptimizerPlanThunk({ planId }))}
        onStop={() => dispatch(stopOptimizerPlanThunk({ planId }))}
        onDelete={() => {
          void dispatch(deleteOptimizerPlanThunk({ planId })).unwrap().then(() => {
            navigate('/optimizer/plans');
          });
        }}
        onEdit={() => navigate(`/optimizer/plans/${plan.id}/edit`)}
      />
    </div>
  );
}

export default OptimizerPlanDetailPage;
