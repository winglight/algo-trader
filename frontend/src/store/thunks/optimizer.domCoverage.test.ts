import {
  loadOptimizerDomCoverage,
  optimizerServiceAdapters,
  type OptimizerDomCoverageResult
} from './optimizer';
import type { RootState } from '@store/index';
import type { OptimizerDomCoverageEntry } from '@features/optimizer/types';

const assert = (condition: unknown, message: string): void => {
  if (!condition) {
    throw new Error(message);
  }
};

const createState = (jobs: Array<{ id: string; symbol?: string }>, token = 'token'): RootState => {
  const optimizerJobs = jobs.map(({ id, symbol }) => ({
    id,
    legacyJobId: id,
    planId: id,
    strategyId: 'demo-strategy',
    objective: 'sharpe',
    status: 'completed' as const,
    progress: 1,
    createdAt: '2024-06-14T00:00:00.000Z',
    updatedAt: '2024-06-14T00:05:00.000Z',
    metadata: symbol ? { symbol } : {},
    parameterSpace: { base: {}, features: {} },
    result: null,
    error: null
  }));

  return {
    auth: { token } as RootState['auth'],
    optimizer: {
      jobs: optimizerJobs,
      status: 'succeeded',
      error: undefined,
      selectedJobId: optimizerJobs[0]?.id ?? null,
      fallbackMode: 'websocket',
      domCoverage: [],
      domCoverageStatus: 'idle',
      domCoverageError: undefined,
      domCoverageJobId: null,
      domCoverageSymbol: null,
      jobDeletionStatus: {},
      jobDeletionError: {}
    } as RootState['optimizer'],
    optimizerPlans: {
      plans: [],
      status: 'idle',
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
      combinationAggregatesError: {}
    } as RootState['optimizerPlans'],
    // The remaining slices are not accessed in this test; use type assertion to satisfy RootState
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

const dispatchCollector: Array<unknown> = [];
const dispatch = (action: unknown) => {
  dispatchCollector.push(action);
  return action;
};

const originalFetch = optimizerServiceAdapters.fetchDomCoverage;

try {
  optimizerServiceAdapters.fetchDomCoverage = async () => {
    const entry: OptimizerDomCoverageEntry = {
      symbol: 'ESM4',
      status: 'ready',
      samples: 86400,
      startAt: '2024-06-13T00:00:00.000Z',
      endAt: '2024-06-14T00:00:00.000Z',
      generatedAt: '2024-06-14T00:05:00.000Z'
    };
    return [entry];
  };

  const fulfilled = await loadOptimizerDomCoverage({ jobId: 'job-1', limit: 50 })(
    dispatch,
    () => createState([{ id: 'job-1', symbol: 'ESM4' }]),
    undefined
  );

  assert(
    fulfilled.type === 'optimizer/loadDomCoverage/fulfilled',
    `expected fulfilled action, received ${fulfilled.type}`
  );
  if (!('payload' in fulfilled)) {
    throw new Error('fulfilled action should carry payload');
  }
  const fulfilledPayload = (fulfilled as { payload: OptimizerDomCoverageResult }).payload;
  assert(fulfilledPayload.coverage.length === 1, 'coverage payload should contain one entry');
  assert(
    fulfilledPayload.coverage[0].generatedAt === '2024-06-14T00:05:00.000Z',
    'coverage entry should forward generatedAt timestamp'
  );

  optimizerServiceAdapters.fetchDomCoverage = async () => {
    throw new Error('service unavailable');
  };

  const rejected = await loadOptimizerDomCoverage({ jobId: 'job-1' })(
    dispatch,
    () => createState([{ id: 'job-1', symbol: 'ESM4' }]),
    undefined
  );

  assert(
    rejected.type === 'optimizer/loadDomCoverage/rejected',
    `expected rejected action, received ${rejected.type}`
  );
  assert(
    'error' in rejected && rejected.error?.message === 'service unavailable',
    'rejected action should expose original error message'
  );
} finally {
  optimizerServiceAdapters.fetchDomCoverage = originalFetch;
}

assert(dispatchCollector.length >= 0, 'dispatch collector should be defined');
