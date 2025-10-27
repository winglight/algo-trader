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
  setStrategyPerformance,
  type RequestStatus
} from '@store/slices/strategiesSlice';
import {
  loadStrategyDetail,
  loadStrategyRuntime,
  updateStrategySummarySettings,
  saveStrategyRiskSettings,
  loadStrategyCandles,
  loadStrategyPerformance,
  updateStrategyParameters,
  loadStrategyRiskLogs
} from '@store/thunks/strategies';
import type {
  StrategyDetailSummary,
  StrategyRiskLogsSnapshot,
  StrategyRiskSettings,
  StrategyRuntimeDetail,
  StrategyItem
} from '@features/dashboard/types';

const canonicalId = 'alpha-id';

const baseStrategy: StrategyItem = {
  id: canonicalId,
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
  id: canonicalId,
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
  strategyId: canonicalId,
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
  strategyRecordId: '12',
  strategyId: canonicalId,
  maxPosition: 4,
  forbidPyramiding: true,
  lossThreshold: 1500,
  lossDurationMinutes: 30,
  notifyOnBreach: true,
  createdAt: '2024-05-01T00:00:00Z',
  updatedAt: '2024-05-01T00:05:10Z'
};

const riskLogsSnapshot: StrategyRiskLogsSnapshot = {
  strategyId: canonicalId,
  page: 1,
  pageSize: 5,
  total: 2,
  hasNext: false,
  generatedAt: '2024-05-01T09:30:00Z',
  entries: [
    {
      timestamp: '2024-05-01T09:25:00Z',
      level: 'WARNING',
      action: 'protective_stop',
      status: 'triggered',
      message: 'Protective stop triggered',
      context: { event: 'strategy.protective_stop.triggered' }
    },
    {
      timestamp: '2024-05-01T09:10:00Z',
      level: 'INFO',
      action: 'order_block',
      status: 'blocked',
      message: 'Order blocked by guard',
      context: { event: 'strategy.order.blocked', reason: 'position_limit' }
    }
  ]
};

const refreshedRuntime: StrategyRuntimeDetail = {
  strategyId: canonicalId,
  status: { active: true, enabled: true },
  snapshot: {
    summary: { eventsProcessed: 22, signals: 4 },
    refreshedAt: '2024-05-01T00:10:00Z'
  },
  triggerCount: 5,
  lastTriggeredAt: '2024-05-01T00:09:55Z'
};

const summaryUpdate: StrategyDetailSummary = {
  id: canonicalId,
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
  strategyRecordId: '12',
  strategyId: canonicalId,
  maxPosition: 2,
  forbidPyramiding: false,
  lossThreshold: 1000,
  lossDurationMinutes: 15,
  notifyOnBreach: false,
  updatedAt: '2024-05-01T00:15:00Z'
};

const candleSnapshot = {
  symbol: 'ESM4',
  interval: '5m',
  intervalSeconds: 300,
  refreshedAt: '2024-05-01T00:05:00Z',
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

const dayPerformance = {
  summary: { totalPnl: 120 },
  orders: [],
  totalOrders: 0,
  page: 1,
  pageSize: 10,
  hasNext: false,
  period: 'day',
  charts: null,
  calendar: null
};

const weekPerformance = {
  summary: { totalPnl: 720 },
  orders: [],
  totalOrders: 0,
  page: 1,
  pageSize: 10,
  hasNext: false,
  period: 'week',
  charts: null,
  calendar: null
};

const seededWithPerformance = reducer(
  seeded,
  setStrategyPerformance({ id: canonicalId, period: dayPerformance.period, performance: dayPerformance })
);

assertDeepEqual(
  seededWithPerformance.performance[canonicalId]?.day,
  dayPerformance,
  'setStrategyPerformance should cache daily snapshot under period key'
);

const weekLoaded = reducer(
  seededWithPerformance,
  loadStrategyPerformance.fulfilled(
    { id: canonicalId, period: 'week', performance: weekPerformance, metrics: null },
    'req-perf',
    { strategyId: canonicalId, period: 'week' }
  )
);

assertDeepEqual(
  weekLoaded.performance[canonicalId]?.day,
  dayPerformance,
  'loading week performance should retain existing day snapshot'
);

assertDeepEqual(
  weekLoaded.performance[canonicalId]?.week,
  weekPerformance,
  'loading week performance should cache week snapshot separately'
);

const detailPending = reducer(seeded, loadStrategyDetail.pending('req-1', { strategyId: canonicalId }));

assert(getStatus(detailPending.detailStatus, canonicalId) === 'loading', 'detail status should be loading');
assert(detailPending.detailError[canonicalId] === undefined, 'detail error should be reset');

const detailFulfilled = reducer(
  detailPending,
  loadStrategyDetail.fulfilled(
    { id: canonicalId, detail: detailSnapshot, runtime: runtimeSnapshot, risk: riskSnapshot },
    'req-1',
    { strategyId: canonicalId }
  )
);

assert(
  getStatus(detailFulfilled.detailStatus, canonicalId) === 'succeeded',
  'detail status should be succeeded after fulfillment'
);
assertDeepEqual(detailFulfilled.details[canonicalId], detailSnapshot, 'detail payload should be stored');
assertDeepEqual(
  detailFulfilled.runtime[canonicalId],
  runtimeSnapshot,
  'runtime snapshot should be stored from detail load'
);
assertDeepEqual(detailFulfilled.risk[canonicalId], riskSnapshot, 'risk snapshot should be stored from detail load');
assert(
  getStatus(detailFulfilled.runtimeStatus, canonicalId) === 'succeeded',
  'runtime status should be succeeded after detail load'
);
assert(
  getStatus(detailFulfilled.riskStatus, canonicalId) === 'succeeded',
  'risk status should be succeeded after detail load'
);
assert(
  getStatus(detailFulfilled.summaryStatus, canonicalId) === 'idle',
  'summary status should reset to idle after detail load'
);
assert(
  getStatus(detailFulfilled.riskSaveStatus, canonicalId) === 'idle',
  'risk save status should reset to idle after detail load'
);
assert(detailFulfilled.summaryError[canonicalId] === undefined, 'summary error should clear after detail load');
assert(detailFulfilled.riskSaveError[canonicalId] === undefined, 'risk save error should clear after detail load');

const enrichedItem = detailFulfilled.items.find((item) => item.id === canonicalId);
assert(enrichedItem !== undefined, 'strategy item should still exist after detail load');
assert(enrichedItem?.symbol === 'ESM4', 'item symbol should sync with detail primary symbol');
assert(enrichedItem?.dataSource === 'md-primary', 'item data source should sync with detail');
assert(enrichedItem?.strategyOrigin === 'internal', 'item origin should sync with detail');
assert(enrichedItem?.triggerCount === 2, 'item trigger count should prefer detail payload when provided');
assert(enrichedItem?.lastTriggeredAt === '2024-05-01T00:05:04Z', 'item last triggered should reflect runtime payload');

const runtimePending = reducer(
  detailFulfilled,
  loadStrategyRuntime.pending('req-2', { strategyId: canonicalId, refresh: true })
);
assert(
  getStatus(runtimePending.runtimeStatus, canonicalId) === 'loading',
  'runtime status should be loading while refreshing'
);

const runtimeFulfilled = reducer(
  runtimePending,
  loadStrategyRuntime.fulfilled({ id: canonicalId, runtime: refreshedRuntime }, 'req-2', {
    strategyId: canonicalId,
    refresh: true
  })
);

assert(
  getStatus(runtimeFulfilled.runtimeStatus, canonicalId) === 'succeeded',
  'runtime status should succeed after refresh'
);
assertDeepEqual(
  runtimeFulfilled.runtime[canonicalId],
  refreshedRuntime,
  'runtime snapshot should replace with refreshed payload'
);
assert(
  runtimeFulfilled.details[canonicalId]?.triggerCount === 5,
  'detail trigger count should update from runtime refresh'
);
assert(
  runtimeFulfilled.details[canonicalId]?.lastTriggeredAt === '2024-05-01T00:09:55Z',
  'detail last triggered should update from runtime refresh'
);
assert(
  runtimeFulfilled.details[canonicalId]?.updatedAt === '2024-05-01T00:05:00Z',
  'detail updated timestamp should retain original value when runtime lacks override'
);
assert(
  runtimeFulfilled.items.find((item) => item.id === canonicalId)?.triggerCount === 5,
  'item trigger count should update from runtime refresh'
);

const summaryParams = {
  strategyId: canonicalId,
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

assert(
  getStatus(summaryPending.summaryStatus, canonicalId) === 'loading',
  'summary status should be loading while submitting'
);

const summaryFulfilled = reducer(
  summaryPending,
  updateStrategySummarySettings.fulfilled(
    { id: canonicalId, detail: summaryUpdate },
    'req-3',
    summaryParams
  )
);

assert(
  getStatus(summaryFulfilled.summaryStatus, canonicalId) === 'succeeded',
  'summary status should succeed after save'
);
assert(summaryFulfilled.summaryError[canonicalId] === undefined, 'summary error should remain cleared after success');
assertDeepEqual(
  summaryFulfilled.details[canonicalId],
  summaryUpdate,
  'detail summary should merge latest save response'
);

const updatedItem = summaryFulfilled.items.find((item) => item.id === canonicalId);
assert(updatedItem?.symbol === 'ESU4', 'item symbol should update from summary save');
assert(updatedItem?.dataSource === 'md-secondary', 'item data source should update from summary save');
assert(updatedItem?.strategyOrigin === 'external', 'item origin should update from summary save');
assert(updatedItem?.triggerCount === 6, 'item trigger count should update from summary save');
assert(updatedItem?.lastTriggeredAt === '2024-05-01T00:12:00Z', 'item last triggered should update from summary save');

const riskPending = reducer(
  summaryFulfilled,
  saveStrategyRiskSettings.pending('req-4', {
    strategyId: canonicalId,
    forbidPyramiding: false,
    notifyOnBreach: false
  })
);

assert(
  getStatus(riskPending.riskSaveStatus, canonicalId) === 'loading',
  'risk save status should be loading while submitting'
);

const riskFulfilled = reducer(
  riskPending,
  saveStrategyRiskSettings.fulfilled({ id: canonicalId, risk: savedRisk }, 'req-4', {
    strategyId: canonicalId,
    forbidPyramiding: false,
    notifyOnBreach: false
  })
);

assert(
  getStatus(riskFulfilled.riskSaveStatus, canonicalId) === 'succeeded',
  'risk save status should succeed after save'
);
assert(riskFulfilled.riskSaveError[canonicalId] === undefined, 'risk save error should remain cleared after success');
assertDeepEqual(riskFulfilled.risk[canonicalId], savedRisk, 'risk settings should persist latest save response');
assert(
  getStatus(riskFulfilled.riskStatus, canonicalId) === 'succeeded',
  'risk status should reflect successful save'
);

const parametersPending = reducer(
  riskFulfilled,
  updateStrategyParameters.pending('req-5', {
    strategyId: canonicalId,
    parameters: { fast: 8, slow: 21 }
  })
);

assert(
  getStatus(parametersPending.parameterStatus, canonicalId) === 'loading',
  'parameter status should be loading while submitting'
);
assert(
  parametersPending.parameterError[canonicalId] === undefined,
  'parameter error should clear on new submission'
);

const parametersFulfilled = reducer(
  parametersPending,
  updateStrategyParameters.fulfilled(
    { id: canonicalId, parameters: { fast: 8, slow: 21 } },
    'req-5',
    {
      strategyId: canonicalId,
      parameters: { fast: 8, slow: 21 }
    }
  )
);

assert(
  getStatus(parametersFulfilled.parameterStatus, canonicalId) === 'succeeded',
  'parameter status should succeed after save'
);
assert(parametersFulfilled.parameterError[canonicalId] === undefined, 'parameter error should remain cleared after success');
assertDeepEqual(
  parametersFulfilled.details[canonicalId]?.parameters,
  { fast: 8, slow: 21 },
  'detail parameters should merge updated values'
);

const parametersRejected = reducer(
  parametersFulfilled,
  updateStrategyParameters.rejected(new Error('parameter failed'), 'req-6', {
    strategyId: canonicalId,
    parameters: { fast: 10 }
  })
);

assert(
  getStatus(parametersRejected.parameterStatus, canonicalId) === 'failed',
  'parameter status should be failed on rejection'
);
assert(
  parametersRejected.parameterError[canonicalId] === 'parameter failed',
  'parameter error should store rejection message'
);

const runtimeRejected = reducer(
  parametersRejected,
  loadStrategyRuntime.rejected(new Error('runtime failed'), 'req-7', { strategyId: canonicalId })
);
assert(getStatus(runtimeRejected.runtimeStatus, canonicalId) === 'failed', 'runtime status should be failed on rejection');
assert(runtimeRejected.runtimeError[canonicalId] === 'runtime failed', 'runtime error should be captured on rejection');

const summaryRejected = reducer(
  runtimeRejected,
  updateStrategySummarySettings.rejected(new Error('summary failed'), 'req-8', summaryParams)
);
assert(getStatus(summaryRejected.summaryStatus, canonicalId) === 'failed', 'summary status should be failed on rejection');
assert(summaryRejected.summaryError[canonicalId] === 'summary failed', 'summary error should store rejection message');

const riskRejected = reducer(
  summaryRejected,
  saveStrategyRiskSettings.rejected(new Error('risk failed'), 'req-9', { strategyId: canonicalId })
);
assert(getStatus(riskRejected.riskSaveStatus, canonicalId) === 'failed', 'risk save status should be failed on rejection');
assert(riskRejected.riskSaveError[canonicalId] === 'risk failed', 'risk save error should store rejection message');

const detailRejected = reducer(
  riskRejected,
  loadStrategyDetail.rejected(new Error('detail failed'), 'req-10', { strategyId: canonicalId })
);
assert(getStatus(detailRejected.detailStatus, canonicalId) === 'failed', 'detail status should be failed on rejection');
assert(detailRejected.detailError[canonicalId] === 'detail failed', 'detail error should store rejection message');

const candlesPending = reducer(
  detailRejected,
  loadStrategyCandles.pending('req-11', { strategyId: canonicalId, interval: '5m' })
);
assert(getStatus(candlesPending.candlesStatus, canonicalId) === 'loading', 'candles status should be loading while requesting');
assertDeepEqual(
  candlesPending.candlesRequest[canonicalId],
  { interval: '5m', intervalSeconds: null },
  'candles request should snapshot pending parameters'
);

const candlesFulfilled = reducer(
  candlesPending,
  loadStrategyCandles.fulfilled({ id: canonicalId, candles: candleSnapshot }, 'req-11', {
    strategyId: canonicalId,
    interval: '5m'
  })
);
assert(getStatus(candlesFulfilled.candlesStatus, canonicalId) === 'succeeded', 'candles status should succeed after load');
assertDeepEqual(candlesFulfilled.candles[canonicalId], candleSnapshot, 'candles snapshot should store fulfilled payload');
assertDeepEqual(
  candlesFulfilled.candlesRequest[canonicalId],
  { interval: '5m', intervalSeconds: 300 },
  'candles request should persist after fulfillment'
);

const candlesRejected = reducer(
  candlesFulfilled,
  loadStrategyCandles.rejected(new Error('candles failed'), 'req-12', {
    strategyId: canonicalId,
    interval: '5m'
  })
);
assert(getStatus(candlesRejected.candlesStatus, canonicalId) === 'failed', 'candles status should be failed on rejection');
assert(candlesRejected.candlesError[canonicalId] === 'candles failed', 'candles error should store rejection message');
assertDeepEqual(
  candlesRejected.candlesRequest[canonicalId],
  { interval: '5m', intervalSeconds: 300 },
  'candles request should remain intact on rejection'
);

const realtimeCandles = reducer(
  candlesRejected,
  setStrategyCandles({
    id: canonicalId,
    candles: {
      symbol: 'ESM4',
      interval: '1m',
      candles: candleSnapshot.candles,
      intervalSeconds: 60,
      signals: []
    },
    request: { interval: '1m', intervalSeconds: 60 }
  })
);
assertDeepEqual(
  realtimeCandles.candles[canonicalId],
  {
    symbol: 'ESM4',
    interval: '1m',
    candles: candleSnapshot.candles,
    intervalSeconds: 60,
    signals: []
  },
  'setStrategyCandles should replace the cached snapshot'
);
assertDeepEqual(
  realtimeCandles.candlesRequest[canonicalId],
  { interval: '1m', intervalSeconds: 60 },
  'setStrategyCandles should store the associated request parameters'
);

console.log('strategiesSlice async detail flows tests passed');

const riskLogsLoadState = reducer(
  realtimeCandles,
  loadStrategyRiskLogs.pending('req-logs', { strategyId: canonicalId })
);
assert(
  getStatus(riskLogsLoadState.riskLogsStatus, canonicalId) === 'loading',
  'risk logs status should be loading after dispatch'
);

const riskLogsSuccessState = reducer(
  riskLogsLoadState,
  loadStrategyRiskLogs.fulfilled({ id: canonicalId, logs: riskLogsSnapshot }, 'req-logs', {
    strategyId: canonicalId
  })
);
assert(
  getStatus(riskLogsSuccessState.riskLogsStatus, canonicalId) === 'succeeded',
  'risk logs status should succeed after fulfillment'
);
assertDeepEqual(
  riskLogsSuccessState.riskLogs[canonicalId],
  riskLogsSnapshot,
  'risk logs snapshot should store successful payload'
);

const riskLogsFailureState = reducer(
  riskLogsLoadState,
  loadStrategyRiskLogs.rejected(new Error('logs failed'), 'req-logs', { strategyId: canonicalId })
);
assert(
  getStatus(riskLogsFailureState.riskLogsStatus, canonicalId) === 'failed',
  'risk logs status should fail on rejection'
);
assert(
  riskLogsFailureState.riskLogsError[canonicalId] === 'logs failed',
  'risk logs error should capture rejection reason'
);
