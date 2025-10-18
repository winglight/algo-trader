import {
  loadOptimizerPlans,
  loadOptimizerPlanReports,
  optimizerPlanServiceAdapters,
  runOptimizerPlanThunk,
  stopOptimizerTaskThunk
} from './optimizerPlans';
import type { RootState } from '@store/index';
import type { OptimizerPlan, OptimizerPlanReport } from '@features/optimizerPlans/types';

const assert = (condition: unknown, message: string): void => {
  if (!condition) {
    throw new Error(message);
  }
};

const samplePlan: OptimizerPlan = {
  id: 'plan-1',
  name: '计划A',
  strategy: 'mean-reversion',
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
  createdAt: '2024-06-14T00:05:00.000Z',
  completedAt: null,
  report: null,
  runtime: null,
  message: null,
  combinations: []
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
    toast: {} as RootState['toast']
  } satisfies RootState;
};

const dispatch = (action: unknown) => action;

const originalAdapters = { ...optimizerPlanServiceAdapters };

try {
  optimizerPlanServiceAdapters.listPlans = async () => [samplePlan];
  const loadAction = await loadOptimizerPlans()(dispatch, () => createState(), undefined);
  assert(loadAction.type === 'optimizerPlans/loadAll/fulfilled', '加载计划应返回 fulfilled 状态');
  if (!('payload' in loadAction) || !Array.isArray((loadAction as { payload: OptimizerPlan[] }).payload)) {
    throw new Error('加载计划动作应包含计划数组');
  }
  assert((loadAction as { payload: OptimizerPlan[] }).payload[0].id === 'plan-1', '计划 ID 应匹配');

  optimizerPlanServiceAdapters.runPlan = async () => ({ plan: samplePlan, report: sampleReport });
  const runAction = await runOptimizerPlanThunk({ planId: 'plan-1' })(dispatch, () => createState(), undefined);
  assert(runAction.type === 'optimizerPlans/run/fulfilled', '执行计划应返回 fulfilled 状态');
  assert('payload' in runAction && (runAction as { payload: { plan: OptimizerPlan } }).payload.plan.id === 'plan-1', '执行结果应包含计划 ID');

  optimizerPlanServiceAdapters.stopTask = async () => true;
  const stopTaskAction = await stopOptimizerTaskThunk({ planId: 'plan-1', taskId: 'task-1' })(
    dispatch,
    () => createState({ reports: { 'plan-1': [sampleReport] } }),
    undefined
  );
  assert(stopTaskAction.type === 'optimizerPlans/stopTask/fulfilled', '停止任务应返回 fulfilled 状态');

  optimizerPlanServiceAdapters.listReports = async () => {
    throw new Error('service unavailable');
  };
  const reportAction = await loadOptimizerPlanReports({ planId: 'plan-1' })(dispatch, () => createState({ plans: [samplePlan] }), undefined);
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

