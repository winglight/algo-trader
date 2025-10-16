import { useEffect } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import LoadingIndicator from '@components/layout/LoadingIndicator';
import RouteError from '@components/layout/RouteError';
import OptimizerPlanForm from '@features/optimizerPlans/OptimizerPlanForm';
import PageHeader from './components/PageHeader';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import {
  createOptimizerPlanThunk,
  loadOptimizerPlans,
  updateOptimizerPlanThunk,
  type UpdateOptimizerPlanParams
} from '@store/thunks/optimizerPlans';
import styles from './PageLayout.module.css';

function OptimizerPlanEditPage() {
  const { planId } = useParams<{ planId?: string }>();
  const dispatch = useAppDispatch();
  const navigate = useNavigate();

  const token = useAppSelector((state) => state.auth.token);
  const plans = useAppSelector((state) => state.optimizerPlans.plans);
  const status = useAppSelector((state) => state.optimizerPlans.status);
  const error = useAppSelector((state) => state.optimizerPlans.error);
  const mutationStatus = useAppSelector((state) => state.optimizerPlans.mutationStatus);
  const mutationError = useAppSelector((state) => state.optimizerPlans.mutationError);

  const isCreateMode = !planId;
  const plan = planId ? plans.find((item) => item.id === planId) ?? null : null;

  useEffect(() => {
    if (status === 'idle' && token) {
      void dispatch(loadOptimizerPlans());
    }
  }, [dispatch, status, token]);

  if ((status === 'loading' && plans.length === 0) || (status === 'idle' && !token)) {
    return <LoadingIndicator message="正在加载优化计划..." />;
  }

  if (status === 'failed') {
    return <RouteError status={500} message={error ?? '加载优化计划失败'} />;
  }

  if (!isCreateMode && !plan) {
    return <RouteError status={404} message="未找到指定的优化计划" />;
  }

  const handleSubmit = async (values: UpdateOptimizerPlanParams['changes']) => {
    if (isCreateMode) {
      const created = await dispatch(createOptimizerPlanThunk(values)).unwrap();
      navigate(`/optimizer/plans/${created.id}`);
      return;
    }
    if (planId) {
      await dispatch(updateOptimizerPlanThunk({ planId, changes: values })).unwrap();
      navigate(`/optimizer/plans/${planId}`);
    }
  };

  return (
    <div className={styles.page}>
      <PageHeader
        title={isCreateMode ? '新建优化计划' : `编辑计划：${plan?.name ?? ''}`}
        description="填写参数范围与调度策略，保存后即可在列表中管理执行。"
        actions={[
          {
            label: '返回',
            variant: 'outline',
            onClick: () => navigate(isCreateMode ? '/optimizer/plans' : `/optimizer/plans/${planId}`)
          }
        ]}
      />
      <OptimizerPlanForm
        plan={plan}
        submitting={mutationStatus === 'loading'}
        submitLabel={isCreateMode ? '创建计划' : '保存修改'}
        error={mutationError}
        onSubmit={handleSubmit}
        onCancel={() => navigate(isCreateMode ? '/optimizer/plans' : `/optimizer/plans/${planId}`)}
      />
    </div>
  );
}

export default OptimizerPlanEditPage;
