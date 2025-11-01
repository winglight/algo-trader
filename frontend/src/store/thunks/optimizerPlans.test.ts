import {
  deleteOptimizerPlanThunk,
  loadOptimizerPlans,
  loadOptimizerPlanReports,
  optimizerPlanServiceAdapters,
  runOptimizerPlanThunk,
  startOptimizerPlanThunk,
  stopOptimizerPlanThunk,
  stopOptimizerTaskThunk
} from './optimizerPlans';
import type { OptimizerPlan, OptimizerPlanReport } from '@features/optimizerPlans/types';
import type { RootState } from '@store/index';

const assert = (condition: unknown, message: string): void => {
  if (!condition) {
    throw new Error(message);
  }
};

const samplePlan: OptimizerPlan = {
  id: 'plan-1',
  legacyId: 'legacy-plan-1',
  name: '计划A',
  symbol: 'ESM4',
  algorithm: 'grid',
  baseMetrics: ['obi5'],
  featureMetrics: ['stacking'],
  parameters: { base: {}, features: {} },
  startDate: null,
  endDate: null,
  frequencyMinutes: 60,
  iterations: 200,
  createdAt: '2024-06-14T00:00:00.000Z',
  updatedAt: '2024-06-14T00:05:00.000Z',
  isActive: false,
  lastRunAt: null
};

const sampleReport: OptimizerPlanReport = {
  taskId: 'task-1',
  state: 'running',
  jobId: null,
  createdAt: '2024-06-14T00:05:00.000Z',
  completedAt: null,
  report: null,
  runtime: null,
  message: null,
  summary: {},
  download: null,
  chunks: null,
  lastProgress: null
};

const createState = (overrides?: Partial<RootState['optimizerPlans']>): RootState => {
  return {
    auth: { token: 'token' } as RootState['auth'],
    optimizerPlans: {
      plans: [],
      status: 'succeeded',
      error: undefined,
      selectedPlanId: null,
      mutationStatus: 'idle',
      mutationError: undefined,
      runStatus: 'idle',
      runError: undefined,
      stopTaskStatus: 'idle',
      stopTaskError: undefined,
      reports: {},
      reportsStatus: 'idle',
      reportsError: undefined,
      combinationAggregates: {},
      combinationAggregatesStatus: {},
      combinationAggregatesError: {},
      ...(overrides ?? {})
    } as RootState['optimizerPlans'],
    optimizer: {} as RootState['optimizer'],
    account: {} as RootState['account'],
    orders: {} as RootState['orders'],
    risk: {} as RootState['risk'],
    strategies: {} as RootState['strategies'],
    notifications: {} as RootState['notifications'],
    notificationSettings: {} as RootState['notificationSettings'],
    market: {} as RootState['market'],
    realtime: {} as RootState['realtime'],
    documentation: {} as RootState['documentation'],
    system: {} as RootState['system'],
    logs: {} as RootState['logs'],
    monitor: {} as RootState['monitor'],
    ui: {} as RootState['ui'],
    toast: {} as RootState['toast'],
    backtest: {} as RootState['backtest']
  } satisfies RootState;
};

const createDispatchRecorder = () => {
  const actions: unknown[] = [];
  const dispatch = (action: unknown) => {
    actions.push(action);
    return action;
  };
  return { actions, dispatch };
};

const getToastActions = (actions: unknown[]) =>
  actions.filter((action): action is { type: string; payload: { message: string; variant: string } } => {
    return (
      typeof action === 'object' &&
      action !== null &&
      'type' in action &&
      (action as { type: string }).type === 'toast/addToast'
    );
  });

const originalAdapters = { ...optimizerPlanServiceAdapters };

(async () => {
  try {
    optimizerPlanServiceAdapters.listPlans = async () => [samplePlan];
    const loadRecorder = createDispatchRecorder();
    const loadAction = await loadOptimizerPlans()(loadRecorder.dispatch, () => createState(), undefined);
    assert(loadAction.type === 'optimizerPlans/loadAll/fulfilled', '加载计划应返回 fulfilled 状态');
    if (!('payload' in loadAction) || !Array.isArray((loadAction as { payload: OptimizerPlan[] }).payload)) {
      throw new Error('加载计划动作应包含计划数组');
    }
    assert((loadAction as { payload: OptimizerPlan[] }).payload[0].id === 'plan-1', '计划 ID 应匹配');

    optimizerPlanServiceAdapters.runPlan = async () => ({ plan: samplePlan, report: sampleReport });
    const runRecorder = createDispatchRecorder();
    const runAction = await runOptimizerPlanThunk({ planId: 'plan-1' })(
      runRecorder.dispatch,
      () => createState(),
      undefined
    );
    assert(runAction.type === 'optimizerPlans/run/fulfilled', '执行计划应返回 fulfilled 状态');
    assert(
      'payload' in runAction && (runAction as { payload: { plan: OptimizerPlan } }).payload.plan.id === 'plan-1',
      '执行结果应包含计划 ID'
    );
    const runToasts = getToastActions(runRecorder.actions);
    assert(runToasts.length === 1, '执行计划成功应发送一次 toast 提示');
    assert(runToasts[0].payload.variant === 'success', '执行计划成功 toast 类型应为 success');

    optimizerPlanServiceAdapters.runPlan = async () => {
      throw new Error('service unavailable');
    };
    const runFailRecorder = createDispatchRecorder();
    const runFailAction = await runOptimizerPlanThunk({ planId: 'plan-1' })(
      runFailRecorder.dispatch,
      () => createState(),
      undefined
    );
    assert(runFailAction.type === 'optimizerPlans/run/rejected', '执行计划失败应返回 rejected 状态');
    assert(
      'payload' in runFailAction && runFailAction.payload === 'service unavailable',
      '执行计划失败时应返回错误信息'
    );
    const runFailToasts = getToastActions(runFailRecorder.actions);
    assert(runFailToasts.length === 1, '执行计划失败应发送一次 toast 提示');
    assert(runFailToasts[0].payload.variant === 'error', '执行计划失败 toast 类型应为 error');
    assert(
      runFailToasts[0].payload.message.includes('service unavailable'),
      '执行计划失败 toast 内容应包含错误信息'
    );

    optimizerPlanServiceAdapters.startPlan = async () => samplePlan;
    const startRecorder = createDispatchRecorder();
    const startAction = await startOptimizerPlanThunk({ planId: 'plan-1' })(
      startRecorder.dispatch,
      () => createState(),
      undefined
    );
    assert(startAction.type === 'optimizerPlans/start/fulfilled', '启动计划应返回 fulfilled 状态');
    const startToasts = getToastActions(startRecorder.actions);
    assert(startToasts.length === 1, '启动计划成功应发送一次 toast 提示');
    assert(startToasts[0].payload.variant === 'success', '启动计划成功 toast 类型应为 success');

    optimizerPlanServiceAdapters.startPlan = async () => {
      throw new Error('start failed');
    };
    const startFailRecorder = createDispatchRecorder();
    const startFailAction = await startOptimizerPlanThunk({ planId: 'plan-1' })(
      startFailRecorder.dispatch,
      () => createState(),
      undefined
    );
    assert(startFailAction.type === 'optimizerPlans/start/rejected', '启动计划失败应返回 rejected 状态');
    assert('payload' in startFailAction && startFailAction.payload === 'start failed', '启动失败应返回错误信息');
    const startFailToasts = getToastActions(startFailRecorder.actions);
    assert(startFailToasts.length === 1, '启动计划失败应发送一次 toast 提示');
    assert(startFailToasts[0].payload.variant === 'error', '启动计划失败 toast 类型应为 error');

    optimizerPlanServiceAdapters.stopPlan = async () => samplePlan;
    const stopRecorder = createDispatchRecorder();
    const stopAction = await stopOptimizerPlanThunk({ planId: 'plan-1' })(
      stopRecorder.dispatch,
      () => createState(),
      undefined
    );
    assert(stopAction.type === 'optimizerPlans/stop/fulfilled', '停止计划应返回 fulfilled 状态');
    const stopToasts = getToastActions(stopRecorder.actions);
    assert(stopToasts.length === 1, '停止计划成功应发送一次 toast 提示');
    assert(stopToasts[0].payload.variant === 'success', '停止计划成功 toast 类型应为 success');

    optimizerPlanServiceAdapters.stopPlan = async () => {
      throw new Error('stop failed');
    };
    const stopFailRecorder = createDispatchRecorder();
    const stopFailAction = await stopOptimizerPlanThunk({ planId: 'plan-1' })(
      stopFailRecorder.dispatch,
      () => createState(),
      undefined
    );
    assert(stopFailAction.type === 'optimizerPlans/stop/rejected', '停止计划失败应返回 rejected 状态');
    assert('payload' in stopFailAction && stopFailAction.payload === 'stop failed', '停止失败应返回错误信息');
    const stopFailToasts = getToastActions(stopFailRecorder.actions);
    assert(stopFailToasts.length === 1, '停止计划失败应发送一次 toast 提示');
    assert(stopFailToasts[0].payload.variant === 'error', '停止计划失败 toast 类型应为 error');

    optimizerPlanServiceAdapters.deletePlan = async () => true;
    const deleteRecorder = createDispatchRecorder();
    const deleteAction = await deleteOptimizerPlanThunk({ planId: 'plan-1' })(
      deleteRecorder.dispatch,
      () => createState(),
      undefined
    );
    assert(deleteAction.type === 'optimizerPlans/delete/fulfilled', '删除计划应返回 fulfilled 状态');
    const deleteToasts = getToastActions(deleteRecorder.actions);
    assert(deleteToasts.length === 1, '删除计划成功应发送一次 toast 提示');
    assert(deleteToasts[0].payload.variant === 'success', '删除计划成功 toast 类型应为 success');

    optimizerPlanServiceAdapters.deletePlan = async () => false;
    const deleteFailRecorder = createDispatchRecorder();
    const deleteFailAction = await deleteOptimizerPlanThunk({ planId: 'plan-1' })(
      deleteFailRecorder.dispatch,
      () => createState(),
      undefined
    );
    assert(deleteFailAction.type === 'optimizerPlans/delete/rejected', '删除计划失败应返回 rejected 状态');
    assert(
      'payload' in deleteFailAction &&
        deleteFailAction.payload === '优化计划删除失败或被拒绝',
      '删除计划失败应返回服务拒绝信息'
    );
    const deleteFailToasts = getToastActions(deleteFailRecorder.actions);
    assert(deleteFailToasts.length === 1, '删除计划失败应发送一次 toast 提示');
    assert(deleteFailToasts[0].payload.variant === 'error', '删除计划失败 toast 类型应为 error');

    optimizerPlanServiceAdapters.stopTask = async () => true;
    const stopTaskRecorder = createDispatchRecorder();
    const stopTaskAction = await stopOptimizerTaskThunk({ planId: 'plan-1', taskId: 'task-1' })(
      stopTaskRecorder.dispatch,
      () => createState({ reports: { 'plan-1': [sampleReport] } }),
      undefined
    );
    assert(stopTaskAction.type === 'optimizerPlans/stopTask/fulfilled', '停止任务应返回 fulfilled 状态');

    optimizerPlanServiceAdapters.listReports = async () => {
      throw new Error('service unavailable');
    };
    const reportRecorder = createDispatchRecorder();
    const reportAction = await loadOptimizerPlanReports({ planId: 'plan-1' })(
      reportRecorder.dispatch,
      () => createState({ plans: [samplePlan] }),
      undefined
    );
    assert(reportAction.type === 'optimizerPlans/loadReports/rejected', '加载计划历史失败时应返回 rejected');
  } finally {
    optimizerPlanServiceAdapters.listPlans = originalAdapters.listPlans;
    optimizerPlanServiceAdapters.createPlan = originalAdapters.createPlan;
    optimizerPlanServiceAdapters.updatePlan = originalAdapters.updatePlan;
    optimizerPlanServiceAdapters.deletePlan = originalAdapters.deletePlan;
    optimizerPlanServiceAdapters.startPlan = originalAdapters.startPlan;
    optimizerPlanServiceAdapters.stopPlan = originalAdapters.stopPlan;
    optimizerPlanServiceAdapters.runPlan = originalAdapters.runPlan;
    optimizerPlanServiceAdapters.listReports = originalAdapters.listReports;
    optimizerPlanServiceAdapters.stopTask = originalAdapters.stopTask;
  }
})();

