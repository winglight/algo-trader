import type { StrategyRuntimeDetail } from '@features/dashboard/types';
import type { ActiveSubscriptionSummaryPayload } from '@services/marketApi';
import reducer, {
  setMarketDataSubscriptions,
  setMarketDataSubscriptionsStatus,
  setMarketDataSubscriptionsStreamingEnabled,
  setRealtimeScannerSelections
} from './strategiesSlice';
import {
  loadScannerMetadata,
  loadScannerSelections,
  runScannerChildStrategies,
  loadStrategyTelemetry
} from '../thunks/strategies';

const assert = (condition: unknown, message: string): void => {
  if (!condition) {
    throw new Error(message);
  }
};

const createBaseState = () => reducer(undefined, { type: '@@INIT' } as never);

(() => {
  const baseState = createBaseState();
  assert(
    Array.isArray(baseState.marketDataSubscriptions.items),
    'marketDataSubscriptions should provide an items array in the initial state'
  );
  assert(
    baseState.marketDataSubscriptions.status === 'idle',
    'marketDataSubscriptions should default to idle status'
  );
  assert(
    baseState.marketDataSubscriptions.error === null,
    'marketDataSubscriptions should default to null error'
  );
  assert(
    baseState.marketDataSubscriptions.updatedAt === null,
    'marketDataSubscriptions should start without an updated timestamp'
  );
  assert(
    baseState.marketDataSubscriptions.streamingEnabled === true,
    'marketDataSubscriptions should enable streaming by default'
  );
})();

(() => {
  const baseState = createBaseState();
  const subscriptions = [
    {
      subscriptionId: 'sub-1',
      symbol: 'AAPL',
      enableDom: true,
      ownerCount: 1,
      streams: [
        {
          subscriptionId: 'sub-1',
          streamType: 'dom',
          enabled: true,
          ownerCount: 1,
          totalReferences: null,
          subscribers: []
        }
      ]
    },
    {
      subscriptionId: 'sub-2',
      symbol: 'ES',
      enableBars: false,
      streams: []
    }
  ];
  const telemetry = { source: 'ws', durationMs: 42 };
  const updatedAt = '2024-07-01T08:30:00.000Z';
  const nextState = reducer(
    baseState,
    setMarketDataSubscriptions({
      items: subscriptions as ActiveSubscriptionSummaryPayload[],
      telemetry,
      updatedAt,
      error: null
    })
  );
  assert(
    nextState.marketDataSubscriptions.items.length === 2,
    'setMarketDataSubscriptions should persist the provided list of subscriptions'
  );
  assert(
    nextState.marketDataSubscriptions.items[0]?.subscriptionId === 'sub-1',
    'setMarketDataSubscriptions should store entries verbatim'
  );
  assert(
    nextState.marketDataSubscriptions.telemetry?.source === 'ws',
    'setMarketDataSubscriptions should record telemetry metadata'
  );
  assert(
    nextState.marketDataSubscriptions.updatedAt === updatedAt,
    'setMarketDataSubscriptions should record the updated timestamp'
  );
  assert(
    nextState.marketDataSubscriptions.error === null,
    'setMarketDataSubscriptions should allow clearing previous errors'
  );
  const followUp = reducer(
    nextState,
    setMarketDataSubscriptions({ telemetry: { source: 'follow-up' } })
  );
  assert(
    followUp.marketDataSubscriptions.items === nextState.marketDataSubscriptions.items,
    'setMarketDataSubscriptions should preserve existing items when no replacement list is provided'
  );
  assert(
    followUp.marketDataSubscriptions.telemetry?.source === 'follow-up',
    'setMarketDataSubscriptions should update telemetry independently of items'
  );
})();

(() => {
  const baseState = createBaseState();
  const updatingState = reducer(
    baseState,
    setMarketDataSubscriptionsStatus({ status: 'updating' })
  );
  assert(
    updatingState.marketDataSubscriptions.status === 'updating',
    'setMarketDataSubscriptionsStatus should update the loading flag'
  );
  assert(
    updatingState.marketDataSubscriptions.error === null,
    'setMarketDataSubscriptionsStatus should retain prior errors when none provided'
  );
  const erroredState = reducer(
    updatingState,
    setMarketDataSubscriptionsStatus({ status: 'idle', error: 'failed to sync' })
  );
  assert(
    erroredState.marketDataSubscriptions.status === 'idle',
    'setMarketDataSubscriptionsStatus should allow returning to idle state'
  );
  assert(
    erroredState.marketDataSubscriptions.error === 'failed to sync',
    'setMarketDataSubscriptionsStatus should capture provided error messages'
  );
})();

(() => {
  const baseState = createBaseState();
  const disabled = reducer(
    baseState,
    setMarketDataSubscriptionsStreamingEnabled(false)
  );
  assert(
    disabled.marketDataSubscriptions.streamingEnabled === false,
    'streaming toggle should disable websocket updates when requested'
  );
  const restored = reducer(
    disabled,
    setMarketDataSubscriptionsStreamingEnabled(true)
  );
  assert(
    restored.marketDataSubscriptions.streamingEnabled === true,
    'streaming toggle should re-enable websocket updates when requested'
  );
})();

(() => {
  const baseState = createBaseState();
  const strategyId = 'scanner-1';
  const existingRuntime: StrategyRuntimeDetail = {
    strategyId,
    status: { active: true, enabled: true },
    snapshot: {
      summary: { processed_count: 3 },
      refreshedAt: '2024-06-14T09:00:00.000Z',
      data_push: { source: 'existing' },
      scanner: {
        status: 'idle',
        selections: [{ symbol: 'IBM', rank: 1 }]
      }
    }
  };
  const preloadedState = {
    ...baseState,
    runtime: { ...baseState.runtime, [strategyId]: existingRuntime }
  };

  const selections = [
    { symbol: 'MSFT', rank: 1 },
    { symbol: 'NVDA', rank: 2 }
  ];
  const runtime = {
    status: 'ready',
    selections,
    total_candidates: 42,
    last_run: '2024-06-14T10:30:00.000Z'
  };
  const refreshedAt = '2024-06-14T10:35:00.000Z';

  const nextState = reducer(
    preloadedState,
    loadScannerSelections.fulfilled(
      {
        id: strategyId,
        runtime,
        selections,
        overrides: ['beta'],
        refreshedAt
      },
      'request-1',
      { strategyId }
    )
  );

  const nextRuntime = nextState.runtime[strategyId];
  assert(nextRuntime, 'loadScannerSelections should populate runtime entry for the scanner');
  assert(
    nextRuntime !== existingRuntime,
    'loadScannerSelections should create a new runtime object when merging snapshots'
  );
  const snapshot = nextRuntime!.snapshot;
  assert(snapshot.scanner === runtime, 'scanner snapshot should use the latest runtime payload');
  assert(snapshot.refreshedAt === refreshedAt, 'scanner snapshot should update refreshedAt');
  assert(
    snapshot.data_push === existingRuntime.snapshot.data_push,
    'existing non-scanner snapshot fields should be preserved'
  );
  assert(
    snapshot.summary?.processed_count === 3,
    'existing snapshot summary fields should persist after merge'
  );
  assert(
    Array.isArray(snapshot.scanner?.selections) && snapshot.scanner?.selections?.[0]?.symbol === 'MSFT',
    'scanner selections should be visible through the runtime snapshot after fulfillment'
  );
})();

(() => {
  const baseState = createBaseState();
  const strategyId = 'scanner-2';
  const selections = [{ symbol: 'TSLA', rank: 1 }];
  const runtime = {
    status: 'pending',
    selections,
    total_candidates: 1
  };
  const refreshedAt = '2024-06-14T11:00:00.000Z';

  const nextState = reducer(
    baseState,
    setRealtimeScannerSelections({
      id: strategyId,
      runtime,
      selections,
      overrides: ['manual'],
      refreshedAt
    })
  );

  const runtimeEntry = nextState.runtime[strategyId];
  assert(runtimeEntry, 'setRealtimeScannerSelections should create a runtime entry when missing');
  assert(runtimeEntry?.strategyId === strategyId, 'runtime entry should track the owning strategy id');
  assert(runtimeEntry?.status?.active === false, 'new runtime entry should default to inactive status');
  const snapshot = runtimeEntry!.snapshot;
  assert(snapshot.scanner === runtime, 'realtime scanner updates should surface in the runtime snapshot');
  assert(snapshot.refreshedAt === refreshedAt, 'realtime updates should refresh the snapshot timestamp');
  assert(
    Array.isArray(snapshot.scanner?.selections) && snapshot.scanner?.selections?.[0]?.symbol === 'TSLA',
    'runtime snapshot should expose the latest realtime selections'
  );
  assert(
    snapshot.summary && typeof snapshot.summary === 'object',
    'runtime snapshot should provide a summary object for downstream consumers'
  );
})();

(() => {
  const baseState = createBaseState();
  const uiStrategyId = 'scanner-ui';
  const apiStrategyId = 'scanner-api';
  const selections = [{ symbol: 'AAPL', rank: 1 }];
  const runtime = {
    status: 'ready',
    selections,
    total_candidates: 5
  };
  const refreshedAt = '2024-06-14T12:15:00.000Z';

  const nextState = reducer(
    baseState,
    loadScannerSelections.fulfilled(
      {
        id: apiStrategyId,
        runtime,
        selections,
        overrides: [],
        refreshedAt
      },
      'request-3',
      { strategyId: uiStrategyId }
    )
  );

  const runtimeEntry = nextState.runtime[uiStrategyId];
  assert(runtimeEntry, 'runtime should be available under the requested ui strategy id');
  assert(
    runtimeEntry?.snapshot.scanner?.selections?.[0]?.symbol === 'AAPL',
    'runtime snapshot should expose selections for the ui strategy id'
  );
  assert(
    nextState.runtime[apiStrategyId] === runtimeEntry,
    'runtime should maintain an alias for the api strategy id to avoid orphan data'
  );
})();

(() => {
  const baseState = createBaseState();
  const loadingState = reducer(baseState, loadScannerMetadata.pending('request-1', undefined));
  assert(
    loadingState.scannerMetadataStatus === 'loading',
    'loadScannerMetadata.pending should set status to loading'
  );
  assert(
    loadingState.scannerMetadataError === undefined,
    'loadScannerMetadata.pending should clear previous errors'
  );

  const failureState = reducer(
    loadingState,
    loadScannerMetadata.rejected({ message: 'metadata failed' } as never, 'request-1', undefined)
  );
  assert(
    failureState.scannerMetadataStatus === 'failed',
    'loadScannerMetadata.rejected should mark the status as failed'
  );
  assert(
    failureState.scannerMetadataError === 'metadata failed',
    'loadScannerMetadata.rejected should capture the rejection message'
  );
})();

(() => {
  const baseState = createBaseState();
  const strategyId = 'scanner-run';
  const pendingState = reducer(
    baseState,
    runScannerChildStrategies.pending('request-1', { strategyId, symbols: ['aapl', ' msft '] })
  );
  const pendingStatusMap = pendingState.scannerChildRunStatus[strategyId];
  const pendingErrorMap = pendingState.scannerChildRunError[strategyId];
  assert(pendingStatusMap?.AAPL === 'loading', 'pending state should mark AAPL as loading');
  assert(pendingStatusMap?.MSFT === 'loading', 'pending state should mark MSFT as loading');
  assert(!pendingErrorMap?.AAPL, 'pending state should clear previous errors');

  const children = [
    { id: 'child-aapl', symbol: 'AAPL', status: 'running' },
    { id: 'child-msft', symbol: 'MSFT', status: 'running' }
  ];
  const fulfilledState = reducer(
    pendingState,
    runScannerChildStrategies.fulfilled(
      {
        id: strategyId,
        symbols: ['AAPL', 'MSFT'],
        children,
        parent: { id: 'parent-1' },
        refreshedAt: '2024-06-14T10:35:00.000Z',
        total: 2
      },
      'request-1',
      { strategyId, symbols: ['aapl', ' msft '] }
    )
  );
  const runEntry = fulfilledState.scannerChildren[strategyId];
  assert(runEntry?.items.length === 2, 'fulfilled run should merge returned children');
  const fulfilledStatus = fulfilledState.scannerChildRunStatus[strategyId];
  assert(fulfilledStatus?.AAPL === 'succeeded', 'fulfilled run should mark AAPL as succeeded');
  assert(fulfilledStatus?.MSFT === 'succeeded', 'fulfilled run should mark MSFT as succeeded');

  const rejectionPending = reducer(
    baseState,
    runScannerChildStrategies.pending('request-2', { strategyId, symbols: ['aapl'] })
  );
  const rejectedState = reducer(
    rejectionPending,
    runScannerChildStrategies.rejected(
      { message: '触发失败' } as never,
      'request-2',
      { strategyId, symbols: ['aapl'] }
    )
  );
  const rejectedStatus = rejectedState.scannerChildRunStatus[strategyId];
  const rejectedError = rejectedState.scannerChildRunError[strategyId];
  assert(rejectedStatus?.AAPL === 'failed', 'rejected run should mark status as failed');
  assert(rejectedError?.AAPL === '触发失败', 'rejected run should capture the error message');
})();

(() => {
  const baseState = createBaseState();
  const fulfilled = reducer(
    baseState,
    loadStrategyTelemetry.fulfilled(
      {
        id: 'dom-strategy',
        subscriptions: [
          { symbol: 'ES', interval: '1m', subscribedAt: '2024-07-10T00:00:00Z', refreshedAt: '2024-07-10T00:00:30Z' }
        ],
        signals: [
          { stage: 'entry', side: 'BUY', quantity: 2, timestamp: '2024-07-10T00:00:35Z', risk: { score: 'medium' } }
        ],
        processingLog: [
          {
            step: 'risk-check',
            metric: 1.2,
            threshold: 1.5,
            comparison: '>=',
            passed: false,
            stage: 'risk',
            timestamp: '2024-07-10T00:00:36Z'
          }
        ],
        refreshedAt: '2024-07-10T00:00:40Z'
      },
      'telemetry-request',
      { strategyId: 'dom-strategy' }
    )
  );

  const subscriptionStatus = fulfilled.subscriptionStatusesStatus['dom-strategy'];
  const signalStatus = fulfilled.signalTimelineStatus['dom-strategy'];
  const processingStatus = fulfilled.processingLogStatus['dom-strategy'];
  assert(subscriptionStatus === 'succeeded', 'telemetry fulfilled should mark subscription status succeeded');
  assert(signalStatus === 'succeeded', 'telemetry fulfilled should mark signal status succeeded');
  assert(processingStatus === 'succeeded', 'telemetry fulfilled should mark processing status succeeded');
  assert(fulfilled.subscriptionStatuses['dom-strategy']?.length === 1, 'telemetry should store subscription entries');
  assert(fulfilled.signalTimeline['dom-strategy']?.[0]?.stage === 'entry', 'telemetry should store signal timeline');
  assert(
    fulfilled.processingLog['dom-strategy']?.[0]?.comparison === '>=',
    'telemetry should store processing log comparison'
  );
  assert(
    fulfilled.telemetryRefreshedAt['dom-strategy'] === '2024-07-10T00:00:40Z',
    'telemetry should record refreshed timestamp'
  );
})();
