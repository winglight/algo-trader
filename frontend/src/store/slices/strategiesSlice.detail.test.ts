const normalize = (value: unknown): unknown => {
  if (Array.isArray(value)) {
    return value.map(normalize);
  }
  if (value && typeof value === 'object') {
    return Object.keys(value as Record<string, unknown>)
      .sort()
      .reduce<Record<string, unknown>>((acc, key) => {
        acc[key] = normalize((value as Record<string, unknown>)[key]);
        return acc;
      }, {});
  }
  return value;
};

const assert = (condition: unknown, message: string): void => {
  if (!condition) {
    throw new Error(message);
  }
};

const assertDeepEqual = (left: unknown, right: unknown, message: string): void => {
  const leftJson = JSON.stringify(normalize(left));
  const rightJson = JSON.stringify(normalize(right));
  if (leftJson !== rightJson) {
    throw new Error(`${message}\nExpected: ${rightJson}\nReceived: ${leftJson}`);
  }
};

import reducer, {
  setStrategies,
  setStrategyCandles,
  type RequestStatus
} from '@store/slices/strategiesSlice';
import {
  loadStrategyDetail,
  loadStrategyRuntime,
  updateStrategySummarySettings,
  saveStrategyRiskSettings,
  loadStrategyCandles,
  updateStrategyParameters
} from '@store/thunks/strategies';
import type {
  StrategyDetailSummary,
  StrategyRiskSettings,
  StrategyRuntimeDetail,
  StrategyItem
} from '@features/dashboard/types';

const baseStrategy: StrategyItem = {
  id: 'alpha',
  slug: 'alpha',
  name: 'Alpha',
  symbol: '--',
  status: 'stopped',
  mode: 'paper',
  returnRate: 0,
  description: null,
  templateId: null,
  schedule: null,
  parameters: null,
  metricsSnapshot: null,
  performanceSnapshot: null,
  lastUpdatedAt: null,
  enabled: true,
  active: false,
  tags: null,
  dataSource: null,
  strategyOrigin: null,
  triggerCount: null,
  lastTriggeredAt: null
};

const createInitialState = () => reducer(undefined, { type: '@@INIT' });

const getStatus = (status: Record<string, RequestStatus>, id: string) => status[id] ?? 'idle';

const detailSnapshot: StrategyDetailSummary = {
  id: 'alpha',
  slug: 'alpha',
  name: 'Alpha',
  description: 'Mean reversion strategy',
  strategyType: 'sma_pair',
  primarySymbol: 'ESM4',
  dataSource: 'md-primary',
  strategyOrigin: 'internal',
  triggerCount: 2,
  lastTriggeredAt: '2024-05-01T00:00:00Z',
  updatedAt: '2024-05-01T00:05:00Z',
  schedule: null,
  parameters: { fast: 5 },
  parameterDefinitions: [
    {
      name: 'fast',
      label: 'Fast',
      type: 'number',
      value: 5,
      defaultValue: 3,
      description: 'Fast moving average length',
      options: null,
      min: 1,
      max: 50,
      step: 1
    }
  ]
};

const runtimeSnapshot: StrategyRuntimeDetail = {
  strategyId: 'alpha',
  status: { active: true, enabled: true },
  snapshot: {
    summary: { eventsProcessed: 12 },
    refreshedAt: '2024-05-01T00:05:05Z'
  },
  triggerCount: 3,
  lastTriggeredAt: '2024-05-01T00:05:04Z'
};

const riskSnapshot: StrategyRiskSettings = {
  id: 55,
  strategyRecordId: 12,
  strategyId: 'alpha',
  maxPosition: 4,
  forbidPyramiding: true,
  lossThreshold: 1500,
  lossDurationMinutes: 30,
  notifyOnBreach: true,
  createdAt: '2024-05-01T00:00:00Z',
  updatedAt: '2024-05-01T00:05:10Z'
};

const refreshedRuntime: StrategyRuntimeDetail = {
  strategyId: 'alpha',
  status: { active: true, enabled: true },
  snapshot: {
    summary: { eventsProcessed: 22, signals: 4 },
    refreshedAt: '2024-05-01T00:10:00Z'
  },
  triggerCount: 5,
  lastTriggeredAt: '2024-05-01T00:09:55Z'
};

const summaryUpdate: StrategyDetailSummary = {
  id: 'alpha',
  slug: 'alpha',
  name: 'Alpha',
  description: 'Mean reversion strategy',
  strategyType: 'sma_pair',
  primarySymbol: 'ESU4',
  dataSource: 'md-secondary',
  strategyOrigin: 'external',
  triggerCount: 6,
  lastTriggeredAt: '2024-05-01T00:12:00Z',
  updatedAt: '2024-05-01T00:12:05Z',
  schedule: null,
  parameters: { fast: 5 },
  parameterDefinitions: [
    {
      name: 'fast',
      label: 'Fast',
      type: 'number',
      value: 5,
      defaultValue: 3,
      description: 'Fast moving average length',
      options: null,
      min: 1,
      max: 50,
      step: 1
    }
  ]
};

const savedRisk: StrategyRiskSettings = {
  id: 56,
  strategyRecordId: 12,
  strategyId: 'alpha',
  maxPosition: 2,
  forbidPyramiding: false,
  lossThreshold: 1000,
  lossDurationMinutes: 15,
  notifyOnBreach: false,
  updatedAt: '2024-05-01T00:15:00Z'
};

const candleSnapshot = {
  interval: '5m',
  candles: [
    {
      timestamp: '2024-05-01T00:00:00Z',
      open: 4200,
      high: 4210,
      low: 4190,
      close: 4205,
      volume: 12
    }
  ],
  signals: []
};

const initial = createInitialState();
const seeded = reducer(initial, setStrategies([baseStrategy]));

const detailPending = reducer(seeded, loadStrategyDetail.pending('req-1', { strategyId: 'alpha' }));

assert(getStatus(detailPending.detailStatus, 'alpha') === 'loading', 'detail status should be loading');
assert(detailPending.detailError['alpha'] === undefined, 'detail error should be reset');

const detailFulfilled = reducer(
  detailPending,
  loadStrategyDetail.fulfilled(
    { id: 'alpha', detail: detailSnapshot, runtime: runtimeSnapshot, risk: riskSnapshot },
    'req-1',
    { strategyId: 'alpha' }
  )
);

assert(getStatus(detailFulfilled.detailStatus, 'alpha') === 'succeeded', 'detail status should be succeeded after fulfillment');
assertDeepEqual(detailFulfilled.details['alpha'], detailSnapshot, 'detail payload should be stored');
assertDeepEqual(detailFulfilled.runtime['alpha'], runtimeSnapshot, 'runtime snapshot should be stored from detail load');
assertDeepEqual(detailFulfilled.risk['alpha'], riskSnapshot, 'risk snapshot should be stored from detail load');
assert(getStatus(detailFulfilled.runtimeStatus, 'alpha') === 'succeeded', 'runtime status should be succeeded after detail load');
assert(getStatus(detailFulfilled.riskStatus, 'alpha') === 'succeeded', 'risk status should be succeeded after detail load');
assert(getStatus(detailFulfilled.summaryStatus, 'alpha') === 'idle', 'summary status should reset to idle after detail load');
assert(getStatus(detailFulfilled.riskSaveStatus, 'alpha') === 'idle', 'risk save status should reset to idle after detail load');
assert(detailFulfilled.summaryError['alpha'] === undefined, 'summary error should clear after detail load');
assert(detailFulfilled.riskSaveError['alpha'] === undefined, 'risk save error should clear after detail load');

const enrichedItem = detailFulfilled.items.find((item) => item.id === 'alpha');
assert(enrichedItem !== undefined, 'strategy item should still exist after detail load');
assert(enrichedItem?.symbol === 'ESM4', 'item symbol should sync with detail primary symbol');
assert(enrichedItem?.dataSource === 'md-primary', 'item data source should sync with detail');
assert(enrichedItem?.strategyOrigin === 'internal', 'item origin should sync with detail');
assert(enrichedItem?.triggerCount === 2, 'item trigger count should prefer detail payload when provided');
assert(enrichedItem?.lastTriggeredAt === '2024-05-01T00:05:04Z', 'item last triggered should reflect runtime payload');

const runtimePending = reducer(
  detailFulfilled,
  loadStrategyRuntime.pending('req-2', { strategyId: 'alpha', refresh: true })
);
assert(getStatus(runtimePending.runtimeStatus, 'alpha') === 'loading', 'runtime status should be loading while refreshing');

const runtimeFulfilled = reducer(
  runtimePending,
  loadStrategyRuntime.fulfilled({ id: 'alpha', runtime: refreshedRuntime }, 'req-2', {
    strategyId: 'alpha',
    refresh: true
  })
);

assert(getStatus(runtimeFulfilled.runtimeStatus, 'alpha') === 'succeeded', 'runtime status should succeed after refresh');
assertDeepEqual(runtimeFulfilled.runtime['alpha'], refreshedRuntime, 'runtime snapshot should replace with refreshed payload');
assert(runtimeFulfilled.details['alpha']?.triggerCount === 5, 'detail trigger count should update from runtime refresh');
assert(runtimeFulfilled.details['alpha']?.lastTriggeredAt === '2024-05-01T00:09:55Z', 'detail last triggered should update from runtime refresh');
assert(runtimeFulfilled.details['alpha']?.updatedAt === '2024-05-01T00:05:00Z', 'detail updated timestamp should retain original value when runtime lacks override');
assert(runtimeFulfilled.items.find((item) => item.id === 'alpha')?.triggerCount === 5, 'item trigger count should update from runtime refresh');

const summaryParams = {
  strategyId: 'alpha',
  primarySymbol: 'ESU4',
  dataSource: 'md-secondary',
  strategyOrigin: 'external',
  triggerCount: 6,
  lastTriggeredAt: '2024-05-01T00:12:00Z'
};

const summaryPending = reducer(
  runtimeFulfilled,
  updateStrategySummarySettings.pending('req-3', summaryParams)
);

assert(getStatus(summaryPending.summaryStatus, 'alpha') === 'loading', 'summary status should be loading while submitting');

const summaryFulfilled = reducer(
  summaryPending,
  updateStrategySummarySettings.fulfilled({ id: 'alpha', detail: summaryUpdate }, 'req-3', summaryParams)
);

assert(getStatus(summaryFulfilled.summaryStatus, 'alpha') === 'succeeded', 'summary status should succeed after save');
assert(summaryFulfilled.summaryError['alpha'] === undefined, 'summary error should remain cleared after success');
assertDeepEqual(summaryFulfilled.details['alpha'], summaryUpdate, 'detail summary should merge latest save response');

const updatedItem = summaryFulfilled.items.find((item) => item.id === 'alpha');
assert(updatedItem?.symbol === 'ESU4', 'item symbol should update from summary save');
assert(updatedItem?.dataSource === 'md-secondary', 'item data source should update from summary save');
assert(updatedItem?.strategyOrigin === 'external', 'item origin should update from summary save');
assert(updatedItem?.triggerCount === 6, 'item trigger count should update from summary save');
assert(updatedItem?.lastTriggeredAt === '2024-05-01T00:12:00Z', 'item last triggered should update from summary save');

const riskPending = reducer(
  summaryFulfilled,
  saveStrategyRiskSettings.pending('req-4', { strategyId: 'alpha', forbidPyramiding: false, notifyOnBreach: false })
);

assert(getStatus(riskPending.riskSaveStatus, 'alpha') === 'loading', 'risk save status should be loading while submitting');

const riskFulfilled = reducer(
  riskPending,
  saveStrategyRiskSettings.fulfilled({ id: 'alpha', risk: savedRisk }, 'req-4', {
    strategyId: 'alpha',
    forbidPyramiding: false,
    notifyOnBreach: false
  })
);

assert(getStatus(riskFulfilled.riskSaveStatus, 'alpha') === 'succeeded', 'risk save status should succeed after save');
assert(riskFulfilled.riskSaveError['alpha'] === undefined, 'risk save error should remain cleared after success');
assertDeepEqual(riskFulfilled.risk['alpha'], savedRisk, 'risk settings should persist latest save response');
assert(getStatus(riskFulfilled.riskStatus, 'alpha') === 'succeeded', 'risk status should reflect successful save');

const parametersPending = reducer(
  riskFulfilled,
  updateStrategyParameters.pending('req-5', {
    strategyId: 'alpha',
    parameters: { fast: 8, slow: 21 }
  })
);

assert(
  getStatus(parametersPending.parameterStatus, 'alpha') === 'loading',
  'parameter status should be loading while submitting'
);
assert(
  parametersPending.parameterError['alpha'] === undefined,
  'parameter error should clear on new submission'
);

const parametersFulfilled = reducer(
  parametersPending,
  updateStrategyParameters.fulfilled(
    { id: 'alpha', parameters: { fast: 8, slow: 21 } },
    'req-5',
    {
      strategyId: 'alpha',
      parameters: { fast: 8, slow: 21 }
    }
  )
);

assert(
  getStatus(parametersFulfilled.parameterStatus, 'alpha') === 'succeeded',
  'parameter status should succeed after save'
);
assert(parametersFulfilled.parameterError['alpha'] === undefined, 'parameter error should remain cleared after success');
assertDeepEqual(
  parametersFulfilled.details['alpha']?.parameters,
  { fast: 8, slow: 21 },
  'detail parameters should merge updated values'
);

const parametersRejected = reducer(
  parametersFulfilled,
  updateStrategyParameters.rejected(new Error('parameter failed'), 'req-6', {
    strategyId: 'alpha',
    parameters: { fast: 10 }
  })
);

assert(
  getStatus(parametersRejected.parameterStatus, 'alpha') === 'failed',
  'parameter status should be failed on rejection'
);
assert(
  parametersRejected.parameterError['alpha'] === 'parameter failed',
  'parameter error should store rejection message'
);

const runtimeRejected = reducer(
  parametersRejected,
  loadStrategyRuntime.rejected(new Error('runtime failed'), 'req-7', { strategyId: 'alpha' })
);
assert(getStatus(runtimeRejected.runtimeStatus, 'alpha') === 'failed', 'runtime status should be failed on rejection');
assert(runtimeRejected.runtimeError['alpha'] === 'runtime failed', 'runtime error should be captured on rejection');

const summaryRejected = reducer(
  runtimeRejected,
  updateStrategySummarySettings.rejected(new Error('summary failed'), 'req-8', summaryParams)
);
assert(getStatus(summaryRejected.summaryStatus, 'alpha') === 'failed', 'summary status should be failed on rejection');
assert(summaryRejected.summaryError['alpha'] === 'summary failed', 'summary error should store rejection message');

const riskRejected = reducer(
  summaryRejected,
  saveStrategyRiskSettings.rejected(new Error('risk failed'), 'req-9', { strategyId: 'alpha' })
);
assert(getStatus(riskRejected.riskSaveStatus, 'alpha') === 'failed', 'risk save status should be failed on rejection');
assert(riskRejected.riskSaveError['alpha'] === 'risk failed', 'risk save error should store rejection message');

const detailRejected = reducer(
  riskRejected,
  loadStrategyDetail.rejected(new Error('detail failed'), 'req-10', { strategyId: 'alpha' })
);
assert(getStatus(detailRejected.detailStatus, 'alpha') === 'failed', 'detail status should be failed on rejection');
assert(detailRejected.detailError['alpha'] === 'detail failed', 'detail error should store rejection message');

const candlesPending = reducer(
  detailRejected,
  loadStrategyCandles.pending('req-11', { strategyId: 'alpha', interval: '5m' })
);
assert(getStatus(candlesPending.candlesStatus, 'alpha') === 'loading', 'candles status should be loading while requesting');
assertDeepEqual(
  candlesPending.candlesRequest['alpha'],
  { interval: '5m', dom: false, trend: false },
  'candles request should snapshot pending parameters'
);

const candlesFulfilled = reducer(
  candlesPending,
  loadStrategyCandles.fulfilled({ id: 'alpha', candles: candleSnapshot }, 'req-11', {
    strategyId: 'alpha',
    interval: '5m'
  })
);
assert(getStatus(candlesFulfilled.candlesStatus, 'alpha') === 'succeeded', 'candles status should succeed after load');
assertDeepEqual(candlesFulfilled.candles['alpha'], candleSnapshot, 'candles snapshot should store fulfilled payload');
assertDeepEqual(
  candlesFulfilled.candlesRequest['alpha'],
  { interval: '5m', dom: false, trend: false },
  'candles request should persist after fulfillment'
);

const candlesRejected = reducer(
  candlesFulfilled,
  loadStrategyCandles.rejected(new Error('candles failed'), 'req-12', {
    strategyId: 'alpha',
    interval: '5m'
  })
);
assert(getStatus(candlesRejected.candlesStatus, 'alpha') === 'failed', 'candles status should be failed on rejection');
assert(candlesRejected.candlesError['alpha'] === 'candles failed', 'candles error should store rejection message');
assertDeepEqual(
  candlesRejected.candlesRequest['alpha'],
  { interval: '5m', dom: false, trend: false },
  'candles request should remain intact on rejection'
);

const realtimeCandles = reducer(
  candlesRejected,
  setStrategyCandles({
    id: 'alpha',
    candles: {
      interval: '1m',
      candles: candleSnapshot.candles,
      signals: [],
      trend: [],
      dom: []
    },
    request: { interval: '1m', dom: true, trend: false }
  })
);
assertDeepEqual(
  realtimeCandles.candles['alpha'],
  {
    interval: '1m',
    candles: candleSnapshot.candles,
    signals: [],
    trend: [],
    dom: []
  },
  'setStrategyCandles should replace the cached snapshot'
);
assertDeepEqual(
  realtimeCandles.candlesRequest['alpha'],
  { interval: '1m', dom: true, trend: false },
  'setStrategyCandles should store the associated request parameters'
);

console.log('strategiesSlice async detail flows tests passed');
