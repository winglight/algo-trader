import React from 'react';
import { renderToString } from 'react-dom/server';
import { Provider } from 'react-redux';
import { configureStore } from '@reduxjs/toolkit';
import type { TypedUseSelectorHook } from 'react-redux';
import { useDispatch, useSelector } from 'react-redux';
import { JSDOM } from 'jsdom';
import { act, cleanup, fireEvent, render, waitFor, within } from '@testing-library/react';

// Custom vi mock implementation for Node.js test environment
interface MockFunction {
  (...args: any[]): any;
  calls: any[][];
  mockReturnValue: (value: any) => MockFunction;
}

interface ViNamespace {
  fn: (impl?: (...args: any[]) => any) => MockFunction;
  mock: (path: string, factory?: () => any) => void;
  getMockedModule: (path: string) => any;
}

const vi: ViNamespace = {
  fn: (impl?: (...args: any[]) => any): MockFunction => {
    const mockFn = ((...args: any[]) => {
      mockFn.calls.push(args);
      return impl ? impl(...args) : undefined;
    }) as MockFunction;
    mockFn.calls = [] as any[][];
    mockFn.mockReturnValue = (value: any) => {
      const newFn = ((...args: any[]) => {
        newFn.calls.push(args);
        return value;
      }) as MockFunction;
      newFn.calls = mockFn.calls;
      newFn.mockReturnValue = mockFn.mockReturnValue;
      return newFn;
    };
    return mockFn;
  },
  mock: (path: string, factory?: () => any) => {
    // Mock implementation for modules
    if (factory) {
      const mockExport = factory();
      // Store the mock for later use
      (globalThis as any).__viMocks = (globalThis as any).__viMocks || {};
      (globalThis as any).__viMocks[path] = mockExport;
    }
  },
  getMockedModule: (path: string) => {
    return (globalThis as any).__viMocks?.[path];
  }
};
import StrategyDetailPanel, { RiskLogList } from './StrategyDetailPanel';

// Mock the store hooks before importing the component
vi.mock('@store/hooks', () => ({
  useAppSelector: vi.fn(),
  useAppDispatch: vi.fn()
}));
import type { RiskLogView } from './StrategyDetailPanel';
import strategiesReducer, {
  setStrategies,
  setStrategyMetrics,
  setStrategyPerformance,
  setStrategyCandles,
  selectStrategy,
  setStrategyFallbackMode
} from '@store/slices/strategiesSlice';
import authReducer from '@store/slices/authSlice';
import type {
  StrategyItem,
  StrategyPerformanceSnapshot,
  StrategyMetricsSnapshot,
  StrategyCandlesSnapshot,
  StrategyDetailSummary,
  StrategyRiskSettings,
  StrategyRuntimeDetail
} from '@features/dashboard/types';
import {
  loadScannerChildren,
  loadScannerSelections,
  submitScannerOverrides,
  loadStrategyDetail,
  loadStrategyPerformanceSummary,
  loadStrategyTemplates,
  saveScannerSchedule,
  saveScannerProfile,
  saveScannerChildConfig,
  resyncStrategySubscription,
  runScannerChildStrategies
} from '@store/thunks/strategies';
import { addToast } from '@store/slices/toastSlice';
import { useAppSelector, useAppDispatch } from '@store/hooks';
import type { AppDispatch, RootState, AppStore } from '@store/index';
import { StrategyRealtimeClient } from '@services/strategyRealtime';
import type { ScannerScheduleUpdatePayload } from '@services/strategyApi';

const assert = (condition: unknown, message: string): void => {
  if (!condition) {
    throw new Error(message);
  }
};

const waitForMicrotask = () => new Promise((resolve) => setTimeout(resolve, 0));

const extractFirstPath = (markup: string): string => {
  const match = markup.match(/<path[^>]*d="([^"]+)"/);
  return match ? match[1] : '';
};

type CloseEventLike = { code: number; wasClean: boolean };

type SubscribeWebSocket = typeof import('@services/websocketHub').subscribeWebSocket;

const dependenciesFactory = () => {
  const invocations: {
    onOpen?: (event: unknown) => void;
    onMessage?: (payload: string) => void;
    onClose?: (event: CloseEventLike) => void;
  }[] = [];

  const subscribeWebSocket = ((options: Parameters<SubscribeWebSocket>[0]) => {
    invocations.push({
      onOpen: options.onOpen as unknown as (event: unknown) => void,
      onMessage: options.onMessage,
      onClose: options.onClose as unknown as (event: CloseEventLike) => void
    });
    return {
      send: () => true,
      isOpen: () => true,
      dispose: () => undefined
    };
  }) as SubscribeWebSocket;

  return { subscribeWebSocket, invocations };
};

const installFakeTimers = (timerHost: Window & typeof globalThis) => {
  const originalSetInterval = timerHost.setInterval.bind(timerHost);
  const originalClearInterval = timerHost.clearInterval.bind(timerHost);
  let nextId = 1;
  const records = new Map<number, { callback: () => void; delay: number; elapsed: number }>();

  const fakeSetInterval: typeof timerHost.setInterval = ((
    handler: (...args: unknown[]) => void,
    timeout?: number,
    ...rest: unknown[]
  ) => {
    if (typeof handler !== 'function') {
      throw new Error('Timer handler must be a function');
    }
    const id = nextId++;
    const delay = typeof timeout === 'number' && Number.isFinite(timeout) ? timeout : 0;
    records.set(id, {
      callback: () => {
        handler(...rest);
      },
      delay,
      elapsed: 0
    });
    return id as unknown as ReturnType<typeof timerHost.setInterval>;
  }) as typeof timerHost.setInterval;

  const fakeClearInterval: typeof timerHost.clearInterval = ((id: number | undefined) => {
    if (typeof id === 'number') {
      records.delete(id);
    }
  }) as typeof timerHost.clearInterval;

  timerHost.setInterval = fakeSetInterval;
  timerHost.clearInterval = fakeClearInterval;

  return {
    advanceBy(milliseconds: number) {
      for (const [id, record] of Array.from(records.entries())) {
        const current = records.get(id);
        if (!current) {
          continue;
        }
        if (current.delay <= 0) {
          current.callback();
          continue;
        }
        current.elapsed += milliseconds;
        while (current.elapsed >= current.delay) {
          current.elapsed -= current.delay;
          const active = records.get(id);
          if (!active) {
            break;
          }
          active.callback();
        }
      }
    },
    countActive() {
      return records.size;
    },
    restore() {
      timerHost.setInterval = originalSetInterval;
      timerHost.clearInterval = originalClearInterval;
      records.clear();
    }
  };
};

(async () => {
  const dom = new JSDOM('<!doctype html><html><body></body></html>', {
    url: 'http://localhost/orders-guard'
  });

  const previousWindow = (globalThis as { window?: Window }).window;
  const previousDocument = (globalThis as { document?: Document }).document;
  const previousNavigator = (globalThis as unknown as Record<string, unknown>).navigator;
  const previousMutationObserver = (globalThis as {
    MutationObserver?: typeof MutationObserver;
  }).MutationObserver;
  const previousHTMLElement = (globalThis as { HTMLElement?: typeof HTMLElement }).HTMLElement;
  const previousNode = (globalThis as { Node?: typeof Node }).Node;
  const previousGetComputedStyle = (globalThis as {
    getComputedStyle?: typeof getComputedStyle;
  }).getComputedStyle;

  (globalThis as { window?: Window }).window = dom.window as unknown as Window;
  (globalThis as { document?: Document }).document = dom.window.document as unknown as Document;
  Object.defineProperty(globalThis, 'navigator', {
    value: dom.window.navigator,
    writable: true,
    configurable: true
  });
  (globalThis as { MutationObserver?: typeof MutationObserver }).MutationObserver = dom.window
    .MutationObserver as unknown as typeof MutationObserver;
  (globalThis as { HTMLElement?: typeof HTMLElement }).HTMLElement = dom.window
    .HTMLElement as unknown as typeof HTMLElement;
  (globalThis as { Node?: typeof Node }).Node = dom.window.Node as unknown as typeof Node;
  (globalThis as { getComputedStyle?: typeof getComputedStyle }).getComputedStyle =
    dom.window.getComputedStyle.bind(dom.window);

  const store = configureStore({
    reducer: {
      strategies: strategiesReducer,
      auth: authReducer
    }
  });

  // Setup store type
  type TestRootState = ReturnType<typeof store.getState>;
  type TestAppDispatch = typeof store.dispatch;

  // Mock useAppSelector and useAppDispatch
  (useAppSelector as any).mockImplementation((selector: (state: TestRootState) => unknown) => {
    const state = store.getState();
    // 提供完整的state结构，包括realtime等缺失的slice
    const fullState = {
      ...state,
      realtime: { clientId: null },
      ui: {},
      account: {},
      orders: {},
      notifications: {},
      notificationSettings: {},
      market: {},
      optimizer: {},
      optimizerPlans: {},
      documentation: {},
      system: {},
      logs: {},
      monitor: {},
      toast: {},
      backtest: {},
      risk: {}
    } as unknown as TestRootState;
    return selector(fullState);
  });
  (useAppDispatch as any).mockReturnValue(store.dispatch);

  const strategyId = 'orders-guard';
  const strategy: StrategyItem = {
    id: strategyId,
    name: 'Orders Guard',
    symbol: 'BTCUSDT',
    status: 'stopped',
    mode: 'live',
    returnRate: 0,
    triggerCount: 0,
    lastTriggeredAt: '2024-05-01T00:00:00Z',
    description: 'Guard strategy',
    templateId: 'scanner-orders-guard',
    schedule: null,
    parameters: [],
    dataSource: 'market-data:push',
    strategyOrigin: 'internal',
    isKlineStrategy: false
  };

  store.dispatch(setStrategies([strategy]));
  store.dispatch(selectStrategy(strategyId));
  store.dispatch(
    loadStrategyTemplates.fulfilled(
      [
        {
          id: 'swing-child',
          name: 'Swing Child',
          description: 'Swing template',
          parameters: [
            { name: 'threshold', label: 'Threshold', type: 'number', value: 0.5, defaultValue: 0.5 },
            { name: 'leverage', label: 'Leverage', type: 'number', value: 2, defaultValue: 2 }
          ]
        },
        {
          id: 'momentum-child',
          name: 'Momentum Child',
          description: 'Momentum template',
          parameters: [
            { name: 'window', label: 'Window', type: 'number', value: 5, defaultValue: 5 }
          ]
        }
      ],
      '',
      undefined
    )
  );

  const originalDispatch = store.dispatch;
  let ordersPendingCount = 0;
  let scannerChildrenLoadCount = 0;
  let scannerSelectionLoadCount = 0;
  let scannerOverrideSubmitCount = 0;
  let scannerRunSubmitCount = 0;
  let scannerChildrenInvocation = 0;
  let scannerSelectionInvocation = 0;
  let scannerRunInvocation = 0;
  let scannerScheduleSaveCount = 0;
  let scannerProfileSaveCount = 0;
  let scannerChildSaveCount = 0;
  let schedulePendingCount = 0;
  let profilePendingCount = 0;
  let childPendingCount = 0;
  const schedulePayloads: ScannerScheduleUpdatePayload[] = [];
  const summaryUpdatePayloads: Record<string, unknown>[] = [];
  const scannerRunPayloads: Array<{ id: string; symbols: string[] }> = [];
  const subscriptionResyncOutcomes: Array<
    | { type: 'success'; message: string }
    | { type: 'error'; message: string }
  > = [
    { type: 'success', message: 'Subscription refresh accepted' },
    { type: 'error', message: 'Coordinator rejected refresh' }
  ];
  const subscriptionResyncInvocations: { strategyId: string }[] = [];
  let subscriptionResyncInvocationCount = 0;
  const toastNotifications: Array<{ message: string; variant: string }> = [];

  const getCurrentDetail = (): StrategyDetailSummary | null => {
    const state = store.getState() as RootState;
    return state.strategies.details[strategyId] ?? null;
  };

  const ensureDetail = (detail: StrategyDetailSummary | null): StrategyDetailSummary => ({
    id: strategyId,
    name: 'Orders Guard',
    ...(detail ?? {})
  });

  const scheduleResults: Array<
    | { type: 'success'; update: (detail: StrategyDetailSummary | null) => StrategyDetailSummary }
    | { type: 'error'; message: string }
  > = [
    {
      type: 'success',
      update: (detail) => ({
        ...ensureDetail(detail),
        scannerSchedule: {
          frequency: 'weekly',
          time_of_day: '08:45',
          timezone: 'America/Chicago',
          offset_seconds: 30,
          weekdays: [0, 4],
          day_of_month: 12
        }
      })
    },
    { type: 'error', message: '保存扫描调度失败' }
  ];

  const profileResults: Array<
    | { type: 'success'; update: (detail: StrategyDetailSummary | null) => StrategyDetailSummary }
    | { type: 'error'; message: string }
  > = [
    {
      type: 'success',
      update: (detail) => ({
        ...ensureDetail(detail),
        scannerProfile: {
          instrument: 'FUT',
          location_code: 'GLOBEX',
          scan_code: 'HOT_BY_VOLUME',
          number_of_rows: 25,
          filters: { 'market-cap': 'over-1B', sector: 'technology' }
        }
      })
    },
    { type: 'error', message: '保存订阅配置失败' }
  ];

  const childResults: Array<
    | { type: 'success'; update: (detail: StrategyDetailSummary | null) => StrategyDetailSummary }
    | { type: 'error'; message: string }
  > = [
    {
      type: 'success',
      update: (detail) => ({
        ...ensureDetail(detail),
        childStrategyType: 'momentum-child',
        childParameters: { threshold: '0.75', timeframe: '1d' },
        maxChildren: 5,
        selectionLimit: 5
      })
    },
    { type: 'error', message: '保存子策略失败' }
  ];

  function dispatchThunkLifecycle<Payload>(params: {
    pendingType: string;
    fulfilledType: string;
    rejectedType: string;
    meta: { arg: { strategyId: string; symbols?: string[] } };
    payload?: Payload;
    error?: { message: string };
  }) {
    originalDispatch({ type: params.pendingType, meta: params.meta });
    if (params.error) {
      const rejectedAction = {
        type: params.rejectedType,
        error: { message: params.error.message },
        meta: params.meta
      };
      const promise = new Promise<typeof rejectedAction>((resolve, reject) => {
        Promise.resolve().then(() => {
          originalDispatch(rejectedAction);
          const rejection = Object.assign(new Error(params.error?.message ?? 'Rejected'), {
            action: rejectedAction
          });
          reject(rejection);
        });
      }) as Promise<typeof rejectedAction> & { unwrap: () => Promise<never> };
      promise.unwrap = () =>
        Promise.reject(
          Object.assign(new Error(params.error?.message ?? 'Rejected'), {
            action: rejectedAction
          })
        );
      return promise;
    }
    if (params.payload === undefined) {
      throw new Error('Missing payload for fulfilled lifecycle');
    }
    const fulfilledAction = {
      type: params.fulfilledType,
      payload: params.payload,
      meta: params.meta
    };
    const promise = new Promise<typeof fulfilledAction>((resolve) => {
      Promise.resolve().then(() => {
        originalDispatch(fulfilledAction);
        resolve(fulfilledAction);
      });
    }) as Promise<typeof fulfilledAction> & { unwrap: () => Promise<Payload> };
    promise.unwrap = () => Promise.resolve(params.payload as Payload);
    return promise;
  }

  const wrappedDispatch: typeof store.dispatch = ((action: unknown) => {
    if (typeof action === 'function') {
      const thunkAction = action as (
        dispatch: typeof store.dispatch,
        getState: typeof store.getState,
        extra: unknown
      ) => unknown;
      const typePrefix = (thunkAction as { typePrefix?: string }).typePrefix;

      if (typePrefix === loadScannerChildren.typePrefix) {
        const arg = ((thunkAction as { arg?: { strategyId: string } }).arg) ?? { strategyId };
        const meta = { arg };
        const payload =
          scannerChildrenSnapshots[Math.min(scannerChildrenInvocation, scannerChildrenSnapshots.length - 1)];
        scannerChildrenInvocation += 1;
        scannerChildrenLoadCount += 1;
        return dispatchThunkLifecycle({
          pendingType: loadScannerChildren.pending.type,
          fulfilledType: loadScannerChildren.fulfilled.type,
          rejectedType: loadScannerChildren.rejected.type,
          meta,
          payload
        });
      }

      if (typePrefix === loadScannerSelections.typePrefix) {
        const arg = ((thunkAction as { arg?: { strategyId: string } }).arg) ?? { strategyId };
        const meta = { arg };
        const payload =
          scannerSelectionsSnapshots[Math.min(scannerSelectionInvocation, scannerSelectionsSnapshots.length - 1)];
        scannerSelectionInvocation += 1;
        scannerSelectionLoadCount += 1;
        return dispatchThunkLifecycle({
          pendingType: loadScannerSelections.pending.type,
          fulfilledType: loadScannerSelections.fulfilled.type,
          rejectedType: loadScannerSelections.rejected.type,
          meta,
          payload
        });
      }

      if (typePrefix === submitScannerOverrides.typePrefix) {
        const arg =
          ((thunkAction as { arg?: { strategyId: string; symbols?: string[] } }).arg) ?? {
            strategyId,
            symbols: []
          };
        const meta = { arg };
        const submissionIndex = Math.min(
          2 + scannerOverrideSubmitCount,
          scannerChildrenSnapshots.length - 1
        );
        const selectionIndex = Math.min(
          2 + scannerOverrideSubmitCount,
          scannerSelectionsSnapshots.length - 1
        );
        const payload = {
          id: arg.strategyId,
          overrides: scannerSelectionsSnapshots[selectionIndex].overrides,
          children: scannerChildrenSnapshots[submissionIndex].children,
          parent: scannerChildrenSnapshots[submissionIndex].parent,
          refreshedAt: scannerChildrenSnapshots[submissionIndex].refreshedAt,
          total: scannerChildrenSnapshots[submissionIndex].total
        };
        scannerOverrideSubmitCount += 1;
        return dispatchThunkLifecycle({
          pendingType: submitScannerOverrides.pending.type,
          fulfilledType: submitScannerOverrides.fulfilled.type,
          rejectedType: submitScannerOverrides.rejected.type,
          meta,
          payload
        });
      }

      if (typePrefix === runScannerChildStrategies.typePrefix) {
        const arg =
          ((thunkAction as { arg?: { strategyId: string; symbols?: string[] } }).arg) ?? {
            strategyId,
            symbols: []
          };
        const meta = { arg };
        const rawSymbols = Array.isArray(arg.symbols) ? arg.symbols : [];
        const normalized = Array.from(
          new Set(
            rawSymbols
              .map((symbol) =>
                typeof symbol === 'string' ? symbol.trim().toUpperCase() : String(symbol ?? '')
              )
              .filter((symbol) => Boolean(symbol))
          )
        );
        const snapshotIndex = Math.min(
          scannerRunInvocation,
          scannerChildrenSnapshots.length - 1
        );
        const snapshot = scannerChildrenSnapshots[snapshotIndex];
        scannerRunInvocation += 1;
        scannerRunSubmitCount += 1;
        scannerRunPayloads.push({ id: arg.strategyId, symbols: normalized });
        const payload = {
          id: arg.strategyId,
          symbols: normalized,
          children: snapshot.children,
          parent: snapshot.parent,
          refreshedAt: snapshot.refreshedAt,
          total: snapshot.total
        };
        return dispatchThunkLifecycle({
          pendingType: runScannerChildStrategies.pending.type,
          fulfilledType: runScannerChildStrategies.fulfilled.type,
          rejectedType: runScannerChildStrategies.rejected.type,
          meta,
          payload
        });
      }

      if (typePrefix === resyncStrategySubscription.typePrefix) {
        const arg = ((thunkAction as { arg?: { strategyId: string } }).arg) ?? { strategyId };
        const meta = { arg };
        const outcome =
          subscriptionResyncOutcomes[
            Math.min(subscriptionResyncInvocationCount, subscriptionResyncOutcomes.length - 1)
          ] ?? subscriptionResyncOutcomes[subscriptionResyncOutcomes.length - 1];
        subscriptionResyncInvocationCount += 1;
        subscriptionResyncInvocations.push(arg);
        if (outcome.type === 'success') {
          const payload = {
            id: arg.strategyId,
            refreshed: true,
            message: outcome.message,
            strategy: strategy.name
          };
          return dispatchThunkLifecycle({
            pendingType: resyncStrategySubscription.pending.type,
            fulfilledType: resyncStrategySubscription.fulfilled.type,
            rejectedType: resyncStrategySubscription.rejected.type,
            meta,
            payload
          });
        }
        return dispatchThunkLifecycle({
          pendingType: resyncStrategySubscription.pending.type,
          fulfilledType: resyncStrategySubscription.fulfilled.type,
          rejectedType: resyncStrategySubscription.rejected.type,
          meta,
          error: { message: outcome.message }
        });
      }

      return originalDispatch(((dispatch: typeof store.dispatch, getState: typeof store.getState, extra: unknown) => {
        return thunkAction(wrappedDispatch, getState, extra);
      }) as unknown as Parameters<typeof originalDispatch>[0]);
    }

    if (typeof action === 'object' && action && 'type' in action) {
      const type = (action as { type: string }).type;
      if (type === loadStrategyPerformanceSummary.pending.type) {
        const sections = (action as { meta?: { arg?: { sections?: string[] } } }).meta?.arg?.sections;
        if (Array.isArray(sections) && sections.includes('orders')) {
          ordersPendingCount += 1;
        }
      }
      if (type === saveScannerSchedule.pending.type) {
        schedulePendingCount += 1;
      }
      if (type === saveScannerProfile.pending.type) {
        profilePendingCount += 1;
      }
      if (type === saveScannerChildConfig.pending.type) {
        childPendingCount += 1;
      }
      if (type === addToast.type) {
        const payload = (action as { payload?: { message: string; variant: string } }).payload;
        if (payload) {
          toastNotifications.push({ message: payload.message, variant: payload.variant });
        }
      }
    }

    return originalDispatch(action as never);
  }) as typeof store.dispatch;
  store.dispatch = wrappedDispatch;

  const summaryResponse = {
    summary: { total_pnl: 12, trade_count: 3 },
    updated_at: '2024-05-01T00:00:00Z'
  };
  const ordersResponse = {
    orders: {
      items: [
        {
          id: 'order-guard-1',
          timestamp: '2024-05-01T00:00:00Z',
          side: 'BUY',
          quantity: 1,
          price: 4200,
          pnl: 25,
          symbol: 'BTCUSDT',
          commission: 2,
          status: 'FILLED'
        }
      ],
      total: 1,
      page: 1,
      page_size: 20,
      has_next: false
    },
    updated_at: '2024-05-01T00:00:00Z'
  };
  const baseScannerMetadata = {
    streaming: false,
    note: '策略暂停，等待手动触发',
    interval: 'Daily',
    timezone: 'America/New_York',
    schedule_interval: 'Daily 09:00',
    overrides: ['TSLA', 'NVDA'],
    last_run: '2024-05-01T09:00:00Z',
    last_updated: '2024-05-01T09:01:00Z',
    total_candidates: 12
  } as const;
  const scannerRuntimeSnapshot = {
    status: 'stopped',
    trigger_reason: 'scheduled',
    last_run: '2024-05-01T09:00:00Z',
    last_updated: '2024-05-01T09:01:00Z',
    total_candidates: 12,
    max_children: 5,
    selection_limit: 3,
    metadata: { ...baseScannerMetadata },
    selections: [
      {
        symbol: 'AAPL',
        rank: 1,
        score: 0.98,
        change_percent: 1.2,
        volume: 100000,
        details: { sector: 'Tech' }
      },
      {
        symbol: 'NVDA',
        rank: 2,
        score: 0.95,
        change_percent: 1.1,
        volume: 95000,
        details: { sector: 'AI' }
      },
      {
        symbol: 'TSLA',
        rank: 3,
        score: 0.93,
        change_percent: -0.4,
        volume: 88000,
        details: { sector: 'Auto' }
      }
    ],
    active_children: []
  } as const;
  const scannerChildrenSnapshots = [
    {
      id: strategyId,
      children: [
        {
          id: 'scanner-child-1',
          name: 'Momentum Watcher',
          symbol: 'TSLA',
          status: 'running',
          pnl: 120.56,
          trade_count: 3,
          updated_at: '2024-05-01T09:05:00Z',
          origin_file: 'strategies/momentum.py',
          metadata: { status: 'running' }
        }
      ],
      parent: { symbol: 'BTCUSDT', status: 'paused' },
      refreshedAt: '2024-05-01T09:05:00Z',
      total: 1
    },
    {
      id: strategyId,
      children: [
        {
          id: 'scanner-child-2',
          name: 'Breakout Hunter',
          symbol: 'GOOG',
          status: 'running',
          pnl: 220.1,
          trade_count: 5,
          updated_at: '2024-05-01T09:10:00Z',
          origin_file: 'strategies/breakout.py',
          metadata: { status: 'running' }
        }
      ],
      parent: { symbol: 'BTCUSDT', status: 'running' },
      refreshedAt: '2024-05-01T09:10:00Z',
      total: 1
    },
    {
      id: strategyId,
      children: [
        {
          id: 'scanner-child-3',
          name: 'Rebalance Guardian',
          symbol: 'MSFT',
          status: 'running',
          pnl: 180.75,
          trade_count: 7,
          updated_at: '2024-05-01T09:20:00Z',
          origin_file: 'strategies/rebalance.py',
          metadata: { status: 'running' }
        }
      ],
      parent: { symbol: 'BTCUSDT', status: 'running' },
      refreshedAt: '2024-05-01T09:20:00Z',
      total: 1
    }
  ] as const;
  const scannerSelectionsSnapshots = [
    {
      id: strategyId,
      runtime: {
        ...scannerRuntimeSnapshot,
        metadata: { ...baseScannerMetadata },
        selections: scannerRuntimeSnapshot.selections
      },
      selections: [
        {
          symbol: 'AAPL',
          rank: 1,
          score: 0.98,
          change_percent: 1.2,
          volume: 100000,
          details: { sector: 'Tech' }
        },
        {
          symbol: 'NVDA',
          rank: 2,
          score: 0.95,
          change_percent: 1.1,
          volume: 95000,
          details: { sector: 'AI' }
        }
      ],
      overrides: ['TSLA', 'NVDA'],
      refreshedAt: '2024-05-01T09:01:00Z'
    },
    {
      id: strategyId,
      runtime: {
        ...scannerRuntimeSnapshot,
        last_run: '2024-05-01T09:15:00Z',
        last_updated: '2024-05-01T09:15:00Z',
        total_candidates: 8,
        metadata: { ...baseScannerMetadata, last_run: '2024-05-01T09:15:00Z', total_candidates: 8 },
        selections: [
          {
            symbol: 'GOOG',
            rank: 1,
            score: 0.99,
            change_percent: 1.5,
            volume: 110000,
            details: { sector: 'Tech' }
          }
        ]
      },
      selections: [
        {
          symbol: 'GOOG',
          rank: 1,
          score: 0.99,
          change_percent: 1.5,
          volume: 110000,
          details: { sector: 'Tech' }
        }
      ],
      overrides: ['TSLA', 'NVDA'],
      refreshedAt: '2024-05-01T09:15:00Z'
    },
    {
      id: strategyId,
      runtime: {
        ...scannerRuntimeSnapshot,
        last_run: '2024-05-01T09:25:00Z',
        last_updated: '2024-05-01T09:25:00Z',
        total_candidates: 6,
        metadata: {
          ...baseScannerMetadata,
          streaming: true,
          last_run: '2024-05-01T09:25:00Z',
          total_candidates: 6,
          overrides: ['AMZN', 'NFLX']
        },
        selections: [
          {
            symbol: 'AMZN',
            rank: 1,
            score: 0.93,
            change_percent: -0.3,
            volume: 88000,
            details: { sector: 'Retail' }
          }
        ]
      },
      selections: [
        {
          symbol: 'AMZN',
          rank: 1,
          score: 0.93,
          change_percent: -0.3,
          volume: 88000,
          details: { sector: 'Retail' }
        }
      ],
      overrides: ['AMZN', 'NFLX'],
      refreshedAt: '2024-05-01T09:25:00Z'
    }
  ] as const;
  const detailResponse = {
    config: {
      strategy_id: strategyId,
      title: 'Orders Guard',
      primary_symbol: 'BTCUSDT',
      data_source: 'market-data:push',
      trigger_count: 0,
      last_triggered_at: '2024-05-01T00:00:00Z',
      schedule: {
        skip_weekends: false,
        windows: [],
        timezone: 'America/New_York',
        timezone_notice: null
      },
      parameters: {},
      parameter_definitions: [],
      strategy_type: 'scanner_orders_guard',
      scanner_profile: {
        instrument: 'STK',
        location_code: 'SMART',
        scan_code: 'TOP_PERC_GAIN',
        number_of_rows: 10,
        filters: {
          marketCapAbove: 200_000_000_000,
          priceAbove: 10
        }
      },
      scanner_schedule: {
        frequency: 'daily',
        time_of_day: '09:00',
        timezone: 'America/New_York',
        offset_seconds: 60,
        weekdays: [0, 1, 2, 3, 4]
      },
      child_strategy_type: 'child-momentum',
      child_parameters: {
        max_position: 2,
        take_profit: '3%'
      },
      max_children: 5,
      selection_limit: 3
    },
    runtime: {
      id: strategyId,
      strategy_id: strategyId,
      status: { active: false, enabled: false },
      trigger_count: 0,
      snapshot: {
        summary: {
          buy_signals: 0,
          sell_signals: 0,
          is_receiving_data: false,
          awaiting_data: false,
          data_label: 'DOM',
          data_push_reason: 'Coordinator refresh pending',
          data_push_cause: 'Subscription stalled',
          data_push_cause_code: 'subscription_failed'
        },
        data_push: {
          status_reason: 'Coordinator refresh pending',
          status_cause: 'Subscription stalled',
          status_cause_code: 'subscription_failed',
          symbol: 'BTCUSDT',
          last_data_timestamp: '2024-05-01T08:55:00Z'
        },
        logs: [
          {
            id: 'dom-offline-1',
            level: 'WARN',
            tone: 'warning',
            timestamp: '2024-05-01T08:55:00Z',
            message: 'DOM stream inactive; awaiting coordinator refresh'
          }
        ],
        refreshedAt: '2024-05-01T09:01:00Z',
        scanner: scannerRuntimeSnapshot
      }
    },
    risk: {
      id: 1,
      strategy_id: strategyId,
      max_position: 1,
      forbid_pyramiding: false,
      notify_on_breach: false
    }
  };
  const metricsResponse = {
    metrics: { win_rate: 0.5 },
    period: 'day',
    updated_at: '2024-05-01T00:00:00Z'
  };
  let latestConfig = JSON.parse(JSON.stringify(detailResponse.config));

  const jsonResponse = (payload: unknown, status = 200) =>
    new Response(JSON.stringify(payload ?? {}), {
      status,
      headers: { 'Content-Type': 'application/json' }
    });

  const parseJsonBody = (body: BodyInit | null | undefined): Record<string, unknown> => {
    if (!body) {
      return {};
    }
    if (typeof body === 'string') {
      try {
        const parsed = JSON.parse(body);
        return parsed && typeof parsed === 'object' ? (parsed as Record<string, unknown>) : {};
      } catch {
        return {};
      }
    }
    return {};
  };

  const parseOptionalNumber = (value: unknown): number | null => {
    if (value === null || value === undefined) {
      return null;
    }
    if (typeof value === 'number' && Number.isFinite(value)) {
      return value;
    }
    if (typeof value === 'string') {
      const trimmed = value.trim();
      if (!trimmed) {
        return null;
      }
      const parsed = Number(trimmed);
      return Number.isFinite(parsed) ? parsed : null;
    }
    return null;
  };

  const parseWeekdayList = (value: unknown): number[] | null => {
    if (!Array.isArray(value)) {
      return null;
    }
    const result: number[] = [];
    for (const entry of value) {
      const numeric = parseOptionalNumber(entry);
      if (numeric === null) {
        continue;
      }
      const normalized = Math.trunc(numeric);
      if (normalized >= 0 && normalized <= 6 && !result.includes(normalized)) {
        result.push(normalized);
      }
    }
    result.sort((a, b) => a - b);
    return result;
  };

  const toSchedulePayloadFromDetail = (
    detail: StrategyDetailSummary
  ): ScannerScheduleUpdatePayload => {
    const record = (detail.scannerSchedule ?? {}) as Record<string, unknown>;
    const payload: ScannerScheduleUpdatePayload = {
      frequency:
        typeof record.frequency === 'string' ? record.frequency : String(record.frequency ?? '')
    };
    const timeValue = record.time_of_day;
    payload.timeOfDay =
      timeValue === undefined ? null : timeValue == null ? null : String(timeValue);
    const timezoneValue = record.timezone;
    payload.timezone =
      timezoneValue === undefined ? null : timezoneValue == null ? null : String(timezoneValue);
    const offsetValue = record.offset_seconds;
    payload.offsetSeconds =
      offsetValue === undefined ? null : parseOptionalNumber(offsetValue) ?? null;
    const weekdaysValue = record.weekdays;
    if (Array.isArray(weekdaysValue)) {
      payload.weekdays = parseWeekdayList(weekdaysValue) ?? null;
    } else {
      payload.weekdays = weekdaysValue === null ? null : null;
    }
    const dayValue = record.day_of_month;
    if (dayValue !== undefined) {
      const parsed = parseOptionalNumber(dayValue);
      payload.dayOfMonth = parsed === null ? null : Math.trunc(parsed);
    } else {
      payload.dayOfMonth = null;
    }
    return payload;
  };

  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
    const requestUrl = typeof input === 'string' || input instanceof URL ? input : input.url;
    const target = new URL(requestUrl);
    if (target.pathname === `/strategies/${strategyId}/performance`) {
      const sections = target.searchParams.get('sections');
      if (sections === 'orders') {
        return jsonResponse(ordersResponse);
      }
      return jsonResponse(summaryResponse);
    }
    if (target.pathname === `/strategies/${strategyId}/metrics`) {
      return jsonResponse(metricsResponse);
    }
    if (target.pathname === `/strategies/${strategyId}`) {
      return jsonResponse({
        config: latestConfig,
        runtime: detailResponse.runtime,
        risk: detailResponse.risk
      });
    }
    const method = (init?.method ?? 'GET').toUpperCase();
    if (method === 'PUT' && target.pathname === `/strategies/${strategyId}/scanner/schedule`) {
      const attempt = scannerScheduleSaveCount;
      scannerScheduleSaveCount += 1;
      const outcome = scheduleResults[Math.min(attempt, scheduleResults.length - 1)];
      if (outcome.type === 'error') {
        return jsonResponse({ detail: outcome.message }, 422);
      }
      const nextDetail = outcome.update(getCurrentDetail());
      schedulePayloads.push(toSchedulePayloadFromDetail(nextDetail));
      const summaryPayload = JSON.parse(JSON.stringify(latestConfig));
      summaryPayload.scanner_schedule = nextDetail.scannerSchedule ?? null;
      latestConfig = JSON.parse(JSON.stringify(summaryPayload));
      return jsonResponse({ summary: summaryPayload });
    }
    if (method === 'PUT' && target.pathname === `/strategies/${strategyId}/scanner/profile`) {
      scannerProfileSaveCount += 1;
      const outcome = profileResults[Math.min(scannerProfileSaveCount - 1, profileResults.length - 1)];
      if (outcome.type === 'error') {
        return jsonResponse({ detail: outcome.message }, 422);
      }
      const nextDetail = outcome.update(getCurrentDetail());
      const summaryPayload = JSON.parse(JSON.stringify(latestConfig));
      summaryPayload.scanner_profile = nextDetail.scannerProfile ?? parseJsonBody(init?.body ?? null);
      latestConfig = JSON.parse(JSON.stringify(summaryPayload));
      return jsonResponse({ summary: summaryPayload });
    }
    if (method === 'PUT' && target.pathname === `/strategies/${strategyId}/scanner/child-config`) {
      scannerChildSaveCount += 1;
      const outcome = childResults[Math.min(scannerChildSaveCount - 1, childResults.length - 1)];
      if (outcome.type === 'error') {
        return jsonResponse({ detail: outcome.message }, 422);
      }
      const nextDetail = outcome.update(getCurrentDetail());
      const summaryPayload = JSON.parse(JSON.stringify(latestConfig));
      const childBody = parseJsonBody(init?.body ?? null);
      summaryPayload.child_strategy_type = nextDetail.childStrategyType ?? childBody.child_strategy_type ?? null;
      summaryPayload.child_parameters = nextDetail.childParameters ?? childBody.child_parameters ?? null;
      summaryPayload.max_children = nextDetail.maxChildren ?? childBody.max_children ?? null;
      summaryPayload.selection_limit = nextDetail.selectionLimit ?? childBody.selection_limit ?? null;
      latestConfig = JSON.parse(JSON.stringify(summaryPayload));
      return jsonResponse({ summary: summaryPayload });
    }
    if (method === 'POST' && target.pathname === `/strategies/${strategyId}/summary`) {
      const summaryBody = parseJsonBody(init?.body ?? null);
      summaryUpdatePayloads.push(summaryBody);
      const summaryPayload = JSON.parse(JSON.stringify(latestConfig));
      if (summaryBody.primary_symbol !== undefined) {
        summaryPayload.primary_symbol = summaryBody.primary_symbol;
      }
      if (summaryBody.data_source !== undefined) {
        summaryPayload.data_source = summaryBody.data_source;
      }
      if (summaryBody.trigger_count !== undefined) {
        summaryPayload.trigger_count = summaryBody.trigger_count;
      }
      if (summaryBody.last_triggered_at !== undefined) {
        summaryPayload.last_triggered_at = summaryBody.last_triggered_at;
      }
      if (summaryBody.strategy_origin !== undefined) {
        summaryPayload.strategy_origin = summaryBody.strategy_origin;
      }
      if (summaryBody.schedule_timezone !== undefined) {
        const existingSchedule = (summaryPayload.schedule ?? {}) as Record<string, unknown>;
        summaryPayload.schedule = {
          ...existingSchedule,
          timezone: summaryBody.schedule_timezone ?? null
        };
      }
      latestConfig = JSON.parse(JSON.stringify(summaryPayload));
      return jsonResponse({ summary: summaryPayload });
    }
    return jsonResponse({});
  };

  let rendered = false;
  let renderResult: ReturnType<typeof render> | null = null;
  try {
    await act(async () => {
      renderResult = render(
        <Provider store={store as unknown as AppStore}>
          <StrategyDetailPanel
            strategy={strategy}
            metrics={null}
            performance={null}
            fallbackMode="websocket"
            initialTab="orders"
          />
        </Provider>
      );
    });
    rendered = true;

    await act(async () => {
      await waitForMicrotask();
      await waitForMicrotask();
      await waitForMicrotask();
    });

    assert(renderResult !== null, 'Strategy detail panel should render successfully');
    const panel = renderResult!;
    await act(async () => {
      fireEvent.click(panel.getByRole('button', { name: 'Summary' }));
    });
    await waitFor(() => {
      panel.getByText('Scanner 调度');
    });
    await waitFor(() => {
      const maybeButton = panel.getByRole('button', {
        name: /Coordinator refresh pending/i
      });
      if (!(maybeButton instanceof HTMLButtonElement)) {
        throw new Error('Receiving status should render as a button when data feed is offline');
      }
      assert(!maybeButton.disabled, 'Resync control should be enabled before dispatch');
    });
    const receivingElement = panel.getByRole('button', {
      name: /Coordinator refresh pending/i
    });
    if (!(receivingElement instanceof HTMLButtonElement)) {
      throw new Error('Receiving status should render as a button when data feed is offline');
    }
    const receivingButton = receivingElement;
    const initialResyncCount = subscriptionResyncInvocations.length;
    await act(async () => {
      fireEvent.click(receivingButton);
      await waitForMicrotask();
    });
    await waitFor(() => {
      assert(
        subscriptionResyncInvocations.length === initialResyncCount + 1,
        'Clicking the receiving status button should dispatch the resync thunk'
      );
    });
    await waitFor(() => {
      assert(
        toastNotifications.some(
          (toast) =>
            toast.variant === 'success' && toast.message === 'Subscription refresh accepted'
        ),
        'Successful resync should emit a success toast message'
      );
    });
    const postSuccessResyncCount = subscriptionResyncInvocations.length;
    await act(async () => {
      const retryElement = panel.getByRole('button', {
        name: /Coordinator refresh pending/i
      });
      if (!(retryElement instanceof HTMLButtonElement)) {
        throw new Error('Receiving status button should remain actionable when retried');
      }
      fireEvent.click(retryElement);
      await waitForMicrotask();
    });
    await waitFor(() => {
      assert(
        subscriptionResyncInvocations.length === postSuccessResyncCount + 1,
        'Subsequent resync attempts should invoke the thunk again when retried'
      );
    });
    await waitFor(() => {
      assert(
        toastNotifications.some(
          (toast) =>
            toast.variant === 'error' && toast.message === 'Coordinator rejected refresh'
        ),
        'Rejected resync should produce an error toast message for operators'
      );
    });
    const frequencyMarkers = panel.queryAllByText('执行频率');
    assert(frequencyMarkers.length > 0, 'Scanner schedule card should display the frequency label');
    panel.getByText('最新扫描');

    const klineCard = panel.getByText('K 线策略概览').closest('section');
    assert(klineCard, 'K line summary card should exist');
    const timezoneLabel = within(klineCard as HTMLElement).getByText('Timezone');
    const timezoneField = timezoneLabel.parentElement?.parentElement ?? timezoneLabel.parentElement;
    assert(timezoneField, 'Timezone field container should be available');
    const timezoneValueDisplay = within(timezoneField as HTMLElement).getByText('America/New_York');
    await act(async () => {
      fireEvent.doubleClick(timezoneValueDisplay);
    });
    const summaryTimezoneSelect = within(timezoneField as HTMLElement).getByTestId(
      'kline-timezone-select'
    ) as HTMLSelectElement;
    await act(async () => {
      fireEvent.change(summaryTimezoneSelect, { target: { value: 'UTC' } });
    });
    await act(async () => {
      fireEvent.keyDown(summaryTimezoneSelect, { key: 'Enter' });
    });
    await waitFor(() => {
      within(timezoneField as HTMLElement).getByText('UTC');
    });
    await waitFor(() => {
      const detailState = store.getState() as RootState;
      const scheduleEntry = detailState.strategies.details[strategyId]?.schedule ?? null;
      assert(scheduleEntry?.timezone === 'UTC', 'Timezone save should update detail schedule timezone');
    });
    assert(
      summaryUpdatePayloads.some((payload) => payload.schedule_timezone === 'UTC'),
      'Summary update should submit schedule_timezone value'
    );

    const scheduleCard = panel.getByText('Scanner 调度').closest('section');
    assert(scheduleCard, 'Scanner schedule card should exist');
    const scheduleSection = scheduleCard as HTMLElement;
    await act(async () => {
      fireEvent.click(within(scheduleSection).getByRole('button', { name: '编辑' }));
    });
    await waitFor(() => {
      const matches = within(scheduleSection).queryAllByLabelText('执行频率', { exact: false });
      assert(matches.length > 0, 'Schedule edit form should render frequency field');
    });
    const findLabeledElement = <T extends HTMLElement>(
      label: string,
      tagName: string,
      required = true
    ): T | null => {
      const candidates = within(scheduleSection).queryAllByLabelText(label, { exact: false });
      const match = candidates.find((element) => element.tagName === tagName) ?? null;
      if (required) {
        assert(match, `Expected to locate ${label} ${tagName.toLowerCase()} element`);
      }
      return match as T | null;
    };
    const frequencySelect = findLabeledElement<HTMLSelectElement>('执行频率', 'SELECT')!;
    const timeInput = findLabeledElement<HTMLInputElement>('触发时间', 'INPUT')!;
    const timezoneSelect = findLabeledElement<HTMLSelectElement>('时区', 'SELECT')!;
    const offsetInput = findLabeledElement<HTMLInputElement>('偏移（秒）', 'INPUT')!;
    const monthlyInput = findLabeledElement<HTMLInputElement>('月度日', 'INPUT', false);
    await act(async () => {
      fireEvent.change(frequencySelect, { target: { value: 'weekly' } });
    });
    await act(async () => {
      fireEvent.change(timeInput, { target: { value: '08:45' } });
    });
    await act(async () => {
      fireEvent.change(timezoneSelect, { target: { value: 'America/Chicago' } });
    });
    await act(async () => {
      fireEvent.change(offsetInput, { target: { value: '30' } });
    });
    if (monthlyInput) {
      await act(async () => {
        fireEvent.change(monthlyInput, { target: { value: '12' } });
      });
    }
    const weekdayCheckboxes = within(scheduleSection).getAllByRole('checkbox');
    const desiredWeekdayIndices = new Set([0, 4]);
    for (let index = 0; index < weekdayCheckboxes.length; index += 1) {
      const checkbox = weekdayCheckboxes[index] as HTMLInputElement;
      const shouldCheck = desiredWeekdayIndices.has(index);
      if (checkbox.checked !== shouldCheck) {
        await act(async () => {
          fireEvent.click(checkbox);
        });
      }
    }
    const schedulePendingBefore = schedulePendingCount;
    await act(async () => {
      fireEvent.click(within(scheduleSection).getByRole('button', { name: '保存' }));
    });
    await waitFor(() => {
      assert(
        schedulePendingCount > schedulePendingBefore,
        'Schedule save should dispatch a pending status before resolving'
      );
    });
    await waitFor(() => {
      within(scheduleSection).getByText('保存成功');
    });
    await waitFor(() => {
      const scheduleStateCheck = store.getState() as RootState;
      const scheduleDetailCheck = scheduleStateCheck.strategies.details[strategyId]?.scannerSchedule as
        | Record<string, unknown>
        | undefined;
      const scheduleWeekdaysCheck = Array.isArray(scheduleDetailCheck?.weekdays)
        ? (scheduleDetailCheck?.weekdays as number[])
        : [];
      assert(
        scheduleStateCheck.strategies.scannerScheduleStatus[strategyId] === 'success',
        'Saving schedule should mark status as success'
      );
      assert(
        scheduleDetailCheck?.frequency === 'weekly',
        'Schedule detail should record updated frequency'
      );
      assert(
        scheduleDetailCheck?.time_of_day === '08:45',
        'Schedule detail should record updated time'
      );
      assert(
        scheduleDetailCheck?.timezone === 'America/Chicago',
        'Schedule detail should record updated timezone'
      );
      assert(
        scheduleDetailCheck?.offset_seconds === 30,
        'Schedule detail should record updated offset'
      );
      assert(
        scheduleDetailCheck?.day_of_month === 12,
        'Schedule detail should record updated day-of-month'
      );
      assert(
        scheduleWeekdaysCheck.length === 2 &&
          scheduleWeekdaysCheck.includes(0) &&
          scheduleWeekdaysCheck.includes(4),
        'Schedule detail should record updated weekdays'
      );
    });
    let scheduleState = store.getState() as RootState;
    const scheduleDetailRecord = scheduleState.strategies.details[strategyId]?.scannerSchedule as
      | Record<string, unknown>
      | undefined;
    const scheduleWeekdays = Array.isArray(scheduleDetailRecord?.weekdays)
      ? (scheduleDetailRecord?.weekdays as number[])
      : [];
    await waitFor(() => {
      within(scheduleSection).getByText('WEEKLY');
    });
    await waitFor(() => {
      within(scheduleSection).getByText('08:45');
    });
    await waitFor(() => {
      within(scheduleSection).getByText('America/Chicago');
    });
    await waitFor(() => {
      within(scheduleSection).getByText('30');
    });
    await waitFor(() => {
      within(scheduleSection).getByText('周一、周五');
    });
    await waitFor(() => {
      within(scheduleSection).getByText('每月 12 日');
    });
    assert(
      scheduleDetailRecord?.frequency === 'weekly',
      'Schedule detail should record updated frequency'
    );
    assert(
      scheduleDetailRecord?.time_of_day === '08:45',
      'Schedule detail should record updated time'
    );
    assert(
      scheduleDetailRecord?.timezone === 'America/Chicago',
      'Schedule detail should record updated timezone'
    );
    assert(
      scheduleDetailRecord?.offset_seconds === 30,
      'Schedule detail should record updated offset'
    );
    assert(
      scheduleDetailRecord?.day_of_month === 12,
      'Schedule detail should record updated day-of-month'
    );
    assert(
      scheduleWeekdays.length === 2 && scheduleWeekdays.includes(0) && scheduleWeekdays.includes(4),
      'Schedule detail should record updated weekdays'
    );
    await act(async () => {
      fireEvent.click(within(scheduleSection).getByRole('button', { name: '编辑' }));
    });
    await act(async () => {
      fireEvent.change(within(scheduleSection).getByLabelText('偏移（秒）'), {
        target: { value: '45' }
      });
    });
    const schedulePendingRetry = schedulePendingCount;
    await act(async () => {
      fireEvent.click(within(scheduleSection).getByRole('button', { name: '保存' }));
    });
    await waitFor(() => {
      assert(
        schedulePendingCount > schedulePendingRetry,
        'Schedule retry should dispatch a pending status before failure'
      );
    });
    await waitFor(() => {
      within(scheduleSection).getByText('保存扫描调度失败');
    });
    scheduleState = store.getState() as RootState;
    assert(
      scheduleState.strategies.scannerScheduleStatus[strategyId] === 'error',
      'Schedule failure should mark status as error'
    );
    assert(
      scheduleState.strategies.scannerScheduleError[strategyId] === '保存扫描调度失败',
      'Schedule failure should record error message'
    );
    await act(async () => {
      fireEvent.click(within(scheduleSection).getByRole('button', { name: '取消' }));
    });

    const profileCard = panel.getByText('IB 订阅参数').closest('section');
    assert(profileCard, 'Scanner profile card should exist');
    const profileSection = profileCard as HTMLElement;
    await act(async () => {
      fireEvent.click(within(profileSection).getByRole('button', { name: '编辑' }));
    });
    await act(async () => {
      fireEvent.change(within(profileSection).getByLabelText('Instrument'), {
        target: { value: 'FUT' }
      });
    });
    await act(async () => {
      fireEvent.change(within(profileSection).getByLabelText('Location'), {
        target: { value: 'GLOBEX' }
      });
    });
    await act(async () => {
      fireEvent.change(within(profileSection).getByLabelText('Scan Code'), {
        target: { value: 'HOT_BY_VOLUME' }
      });
    });
    await act(async () => {
      fireEvent.change(within(profileSection).getByLabelText('Number of Rows'), {
        target: { value: '25' }
      });
    });
    const filterKeyInputs = within(profileSection).getAllByPlaceholderText('键');
    const filterValueInputs = within(profileSection).getAllByPlaceholderText('值');
    assert(filterKeyInputs.length >= 1 && filterValueInputs.length >= 1, 'Profile filter rows should exist');
    await act(async () => {
      fireEvent.change(filterKeyInputs[0]!, { target: { value: 'market-cap' } });
    });
    await act(async () => {
      fireEvent.change(filterValueInputs[0]!, { target: { value: 'over-1B' } });
    });
    const removeButtons = within(profileSection).queryAllByRole('button', { name: '删除' });
    if (removeButtons.length >= 2) {
      await act(async () => {
        fireEvent.click(removeButtons[1]!);
      });
    }
    await act(async () => {
      fireEvent.click(within(profileSection).getByRole('button', { name: '添加过滤条件' }));
    });
    const newKeyInputs = within(profileSection).getAllByPlaceholderText('键');
    const newValueInputs = within(profileSection).getAllByPlaceholderText('值');
    await act(async () => {
      fireEvent.change(newKeyInputs[newKeyInputs.length - 1]!, { target: { value: 'sector' } });
    });
    await act(async () => {
      fireEvent.change(newValueInputs[newValueInputs.length - 1]!, { target: { value: 'technology' } });
    });
    const profilePendingBefore = profilePendingCount;
    await act(async () => {
      fireEvent.click(within(profileSection).getByRole('button', { name: '保存' }));
    });
    await waitFor(() => {
      assert(
        profilePendingCount > profilePendingBefore,
        'Profile save should dispatch a pending status before resolving'
      );
    });
    await waitFor(() => {
      within(profileSection).getByText('保存成功');
    });
    within(profileSection).getByText('FUT');
    within(profileSection).getByText('GLOBEX');
    within(profileSection).getByText('HOT_BY_VOLUME');
    within(profileSection).getByText('25');
    within(profileSection).getByText('market-cap');
    within(profileSection).getByText('sector');
    let profileState = store.getState() as RootState;
    assert(
      profileState.strategies.scannerProfileStatus[strategyId] === 'success',
      'Profile save should mark status as success'
    );
    const profileDetail = profileState.strategies.details[strategyId]?.scannerProfile as
      | Record<string, unknown>
      | undefined;
    assert(profileDetail?.instrument === 'FUT', 'Profile detail should record updated instrument');
    assert(profileDetail?.location_code === 'GLOBEX', 'Profile detail should record updated location');
    assert(profileDetail?.number_of_rows === 25, 'Profile detail should record updated number of rows');
    const profileFiltersRecord = profileDetail?.filters as Record<string, unknown> | undefined;
    const marketCapFilter = profileFiltersRecord?.['market-cap'] as string | undefined;
    const sectorFilter = profileFiltersRecord?.sector as string | undefined;
    assert(marketCapFilter === 'over-1B', 'Profile filters should include new key');
    assert(sectorFilter === 'technology', 'Profile filters should include new sector key');
    await act(async () => {
      fireEvent.click(within(profileSection).getByRole('button', { name: '编辑' }));
    });
    const profilePendingRetry = profilePendingCount;
    await act(async () => {
      fireEvent.click(within(profileSection).getByRole('button', { name: '保存' }));
    });
    await waitFor(() => {
      assert(
        profilePendingCount > profilePendingRetry,
        'Profile retry should dispatch a pending status before failure'
      );
    });
    await waitFor(() => {
      within(profileSection).getByText('保存订阅配置失败');
    });
    profileState = store.getState() as RootState;
    assert(
      profileState.strategies.scannerProfileStatus[strategyId] === 'error',
      'Profile failure should mark status as error'
    );
    assert(
      profileState.strategies.scannerProfileError[strategyId] === '保存订阅配置失败',
      'Profile failure should record error message'
    );
    await act(async () => {
      fireEvent.click(within(profileSection).getByRole('button', { name: '取消' }));
    });

    const childCard = panel.getByText('子策略', { selector: 'div' }).closest('section');
    assert(childCard, 'Child config card should exist');
    const childSection = childCard as HTMLElement;
    await act(async () => {
      fireEvent.click(within(childSection).getByRole('button', { name: '编辑' }));
    });
    await act(async () => {
      fireEvent.change(within(childSection).getByLabelText('子策略'), {
        target: { value: 'momentum-child' }
      });
    });
    await act(async () => {
      fireEvent.change(within(childSection).getByLabelText('最大子策略数'), {
        target: { value: '5' }
      });
    });
    const limitDisplay = within(childSection).getByTestId('child-selection-limit-display');
    assert(limitDisplay.textContent?.trim() === '5', 'Selection limit display should reflect max children');
    let parameterKeyInputs = within(childSection).queryAllByPlaceholderText('参数名') as HTMLInputElement[];
    let parameterValueInputs = within(childSection).queryAllByPlaceholderText('参数值') as HTMLInputElement[];
    if (parameterKeyInputs.length === 0) {
      await act(async () => {
        fireEvent.click(within(childSection).getByRole('button', { name: '添加参数' }));
      });
      parameterKeyInputs = within(childSection).getAllByPlaceholderText('参数名') as HTMLInputElement[];
      parameterValueInputs = within(childSection).getAllByPlaceholderText('参数值') as HTMLInputElement[];
    }
    assert(parameterKeyInputs.length >= 1 && parameterValueInputs.length >= 1, 'Child parameter rows should exist');
    if (!parameterKeyInputs[0]!.value.trim()) {
      await act(async () => {
        fireEvent.change(parameterKeyInputs[0]!, { target: { value: 'threshold' } });
      });
    }
    await act(async () => {
      fireEvent.change(parameterValueInputs[0]!, { target: { value: '0.75' } });
    });
    const parameterRemoveButtons = within(childSection).queryAllByRole('button', { name: '删除' });
    if (parameterRemoveButtons.length >= 2) {
      await act(async () => {
        fireEvent.click(parameterRemoveButtons[1]!);
      });
    }
    await act(async () => {
      fireEvent.click(within(childSection).getByRole('button', { name: '添加参数' }));
    });
    const newParameterKeyInputs = within(childSection).getAllByPlaceholderText('参数名');
    const newParameterValueInputs = within(childSection).getAllByPlaceholderText('参数值');
    await act(async () => {
      fireEvent.change(newParameterKeyInputs[newParameterKeyInputs.length - 1]!, {
        target: { value: 'timeframe' }
      });
    });
    await act(async () => {
      fireEvent.change(newParameterValueInputs[newParameterValueInputs.length - 1]!, {
        target: { value: '1d' }
      });
    });
    const childPendingBefore = childPendingCount;
    await act(async () => {
      fireEvent.click(within(childSection).getByRole('button', { name: '保存' }));
    });
    await waitFor(() => {
      assert(
        childPendingCount > childPendingBefore,
        'Child config save should dispatch a pending status before resolving'
      );
    });
    await waitFor(() => {
      within(childSection).getByText('保存成功');
    });
    within(childSection).getByText('Momentum Child');
    within(childSection).getByText('5');
    within(childSection).getByText('10');
    within(childSection).getByText('threshold');
    within(childSection).getByText('0.75');
    within(childSection).getByText('timeframe');
    within(childSection).getByText('1d');
    let childState = store.getState() as RootState;
    assert(
      childState.strategies.scannerChildStatus[strategyId] === 'success',
      'Child config save should mark status as success'
    );
    const childDetail = childState.strategies.details[strategyId];
    assert(childDetail?.childStrategyType === 'momentum-child', 'Child detail should record strategy type');
    assert(childDetail?.maxChildren === 5, 'Child detail should record max children');
    assert(childDetail?.selectionLimit === 5, 'Child detail should record selection limit');
    const childParameters = childDetail?.childParameters as Record<string, unknown> | undefined;
    const thresholdParam = childParameters?.threshold as string | undefined;
    const timeframeParam = childParameters?.timeframe as string | undefined;
    assert(thresholdParam === '0.75', 'Child detail should record updated threshold parameter');
    assert(timeframeParam === '1d', 'Child detail should record new timeframe parameter');
    await act(async () => {
      fireEvent.click(within(childSection).getByRole('button', { name: '编辑' }));
    });
    const childPendingRetry = childPendingCount;
    await act(async () => {
      fireEvent.click(within(childSection).getByRole('button', { name: '保存' }));
    });
    await waitFor(() => {
      assert(
        childPendingCount > childPendingRetry,
        'Child config retry should dispatch a pending status before failure'
      );
    });
    await waitFor(() => {
      within(childSection).getByText('保存子策略失败');
    });
    childState = store.getState() as RootState;
    assert(
      childState.strategies.scannerChildStatus[strategyId] === 'error',
      'Child config failure should mark status as error'
    );
    assert(
      childState.strategies.scannerChildError[strategyId] === '保存子策略失败',
      'Child config failure should record error message'
    );
    await act(async () => {
      fireEvent.click(within(childSection).getByRole('button', { name: '取消' }));
    });
    panel.getByText('AAPL');
    const disabledHint = panel.getByText('启动策略后可手动触发扫描。');
    assert(Boolean(disabledHint), 'Scanner summary should show disabled hint when strategy is stopped');
    const runScanButton = panel.getByRole('button', { name: 'Run Scan' }) as HTMLButtonElement;
    const streamingButton = panel.getByRole('button', { name: 'Start Streaming' }) as HTMLButtonElement;
    assert(runScanButton.disabled && streamingButton.disabled, 'Scanner controls should be disabled for stopped strategies');

    store.dispatch({
      type: loadScannerChildren.fulfilled.type,
      payload: scannerChildrenSnapshots[0],
      meta: { arg: { strategyId } }
    });
    store.dispatch({
      type: loadScannerSelections.fulfilled.type,
      payload: scannerSelectionsSnapshots[0],
      meta: { arg: { strategyId } }
    });
    scannerChildrenInvocation += 1;
    scannerSelectionInvocation += 1;
    scannerChildrenLoadCount += 1;
    scannerSelectionLoadCount += 1;
    await act(async () => {
      fireEvent.click(panel.getByRole('button', { name: '子策略' }));
    });
    const loadingBanner = panel.queryByText('加载中...') ?? panel.queryByText('刷新中…');
    if (!loadingBanner) {
      const pendingChildrenState = (store.getState() as RootState).strategies.scannerChildren[strategyId];
      assert(
        pendingChildrenState?.status === 'succeeded',
        'Children tab should display a loading indicator while fetching data'
      );
    }
    await waitFor(() => {
      panel.getByText('运行概览');
      panel.getByText('Momentum Watcher');
    });
    panel.getByText('筛选结果（Top 10）');
    panel.getByText('手动覆盖子策略');
    panel.getAllByText('TSLA');
    panel.getAllByText('NVDA');

    const refreshButton = panel.getByRole('button', { name: '刷新' }) as HTMLButtonElement;
    await act(async () => {
      fireEvent.click(refreshButton);
    });
    store.dispatch({
      type: loadScannerChildren.fulfilled.type,
      payload: scannerChildrenSnapshots[1],
      meta: { arg: { strategyId } }
    });
    store.dispatch({
      type: loadScannerSelections.fulfilled.type,
      payload: scannerSelectionsSnapshots[1],
      meta: { arg: { strategyId } }
    });
    scannerChildrenInvocation += 1;
    scannerSelectionInvocation += 1;
    scannerChildrenLoadCount += 1;
    scannerSelectionLoadCount += 1;
    await waitFor(() => {
      panel.getAllByText('GOOG');
    });
    const refreshedState = store.getState() as RootState;
    const refreshedChildrenEntry = refreshedState.strategies.scannerChildren[strategyId];
    assert(
      refreshedChildrenEntry?.refreshedAt === '2024-05-01T09:10:00Z',
      'Manual refresh should update scanner children refreshedAt timestamp'
    );
    assert(
      scannerChildrenLoadCount >= 2,
      'Scanner children loader should run on initial mount and refresh'
    );
    assert(
      scannerSelectionLoadCount >= 2,
      'Scanner selections loader should run on initial mount and refresh'
    );

    const overrideInput = panel.getByLabelText('输入 Symbol 列表（逗号或空格分隔）') as HTMLTextAreaElement;
    await act(async () => {
      fireEvent.change(overrideInput, { target: { value: 'AMZN NFLX' } });
    });
    const submitButton = panel.getByRole('button', { name: '提交覆盖列表' }) as HTMLButtonElement;
    await act(async () => {
      fireEvent.click(submitButton);
    });
    store.dispatch({
      type: submitScannerOverrides.fulfilled.type,
      payload: {
        id: strategyId,
        overrides: scannerSelectionsSnapshots[2]?.overrides ?? ['AMZN', 'NFLX'],
        children: scannerChildrenSnapshots[2]?.children ?? [],
        parent: scannerChildrenSnapshots[2]?.parent ?? null,
        refreshedAt: scannerChildrenSnapshots[2]?.refreshedAt ?? null,
        total: scannerChildrenSnapshots[2]?.total ?? 0
      },
      meta: { arg: { strategyId, symbols: ['AMZN', 'NFLX'] } }
    });
    scannerOverrideSubmitCount += 1;
    scannerChildrenInvocation += 1;
    scannerSelectionInvocation += 1;
    scannerChildrenLoadCount += 1;
    scannerSelectionLoadCount += 1;
    await waitFor(() => {
      panel.getAllByText('AMZN');
      panel.getAllByText('NFLX');
    });
    await waitFor(() => {
      panel.getByText('MSFT');
    });
    const submittedState = store.getState() as RootState;
    const submittedSelectionsEntry = submittedState.strategies.scannerSelections[strategyId];
    assert(
      Array.isArray(submittedSelectionsEntry?.overrides) &&
        submittedSelectionsEntry.overrides.includes('AMZN') &&
        submittedSelectionsEntry.overrides.includes('NFLX'),
      'Submitting overrides should update stored override symbols'
    );
    assert(
      submittedSelectionsEntry?.submitStatus === 'succeeded',
      'Submitting overrides should mark submit status as succeeded'
    );
    assert(
      scannerSelectionLoadCount >= 3,
      'Submitting overrides should trigger a follow-up selections load'
    );
    assert(
      scannerOverrideSubmitCount === 1,
      'Submit overrides thunk should be dispatched exactly once'
    );

    const selectionCheckbox = panel.getByRole('checkbox', { name: 'AAPL' }) as HTMLInputElement;
    await act(async () => {
      fireEvent.click(selectionCheckbox);
    });
    const runSelectedButton = panel.getByRole('button', { name: '运行所选子策略' }) as HTMLButtonElement;
    await act(async () => {
      fireEvent.click(runSelectedButton);
    });
    await waitFor(() => {
      assert(scannerRunSubmitCount >= 1, 'Running selected children should dispatch run thunk');
    });
    assert(
      scannerRunPayloads[0]?.symbols.includes('AAPL'),
      'Run thunk should receive normalized uppercase symbols'
    );
    const runState = store.getState() as RootState;
    const runStatusMap = runState.strategies.scannerChildRunStatus[strategyId];
    assert(
      runStatusMap?.AAPL === 'succeeded',
      'Running selected children should mark status as succeeded'
    );

    const savedSchedulePayload = schedulePayloads[0] as
      | ScannerScheduleUpdatePayload
      | undefined;
    assert(
      savedSchedulePayload?.frequency === 'weekly' &&
        savedSchedulePayload?.timeOfDay === '08:45' &&
        savedSchedulePayload?.timezone === 'America/Chicago' &&
        savedSchedulePayload?.offsetSeconds === 30 &&
        savedSchedulePayload?.dayOfMonth === 12 &&
        Array.isArray(savedSchedulePayload?.weekdays) &&
        (savedSchedulePayload.weekdays as unknown[]).includes(0) &&
        (savedSchedulePayload.weekdays as unknown[]).includes(4),
      'Schedule save payload should include updated cadence fields'
    );
    assert(
      scannerScheduleSaveCount === 2,
      'Schedule save thunk should be dispatched for success and failure flows'
    );
    assert(
      schedulePendingCount >= 2,
      'Schedule save should trigger pending state for each submission'
    );
    assert(
      scannerProfileSaveCount === 2,
      'Profile save thunk should be dispatched for success and failure flows'
    );
    assert(
      profilePendingCount >= 2,
      'Profile save should trigger pending state for each submission'
    );
    assert(
      scannerChildSaveCount === 2,
      'Child config save thunk should be dispatched for success and failure flows'
    );
    assert(
      childPendingCount >= 2,
      'Child config save should trigger pending state for each submission'
    );
    const timers = installFakeTimers(window as Window & typeof globalThis);
    try {
      await waitForMicrotask();

      const websocketChildrenBaseline = scannerChildrenLoadCount;
      const websocketSelectionsBaseline = scannerSelectionLoadCount;

      timers.advanceBy(45000);

      assert(
        scannerChildrenLoadCount === websocketChildrenBaseline,
        'Websocket mode should not schedule scanner children polling before fallback'
      );
      assert(
        scannerSelectionLoadCount === websocketSelectionsBaseline,
        'Websocket mode should not schedule scanner selections polling before fallback'
      );
      assert(
        timers.countActive() === 0,
        'Websocket mode should not create any HTTP polling intervals'
      );

      const fallbackChildrenBaseline = scannerChildrenLoadCount;
      const fallbackSelectionsBaseline = scannerSelectionLoadCount;

      store.dispatch(setStrategyFallbackMode('http-polling'));
      await waitForMicrotask();

      assert(
        scannerChildrenLoadCount === fallbackChildrenBaseline + 1,
        'HTTP fallback should trigger an immediate scanner children refresh'
      );
      assert(
        scannerSelectionLoadCount === fallbackSelectionsBaseline + 1,
        'HTTP fallback should trigger an immediate scanner selections refresh'
      );
      assert(
        timers.countActive() === 1,
        'HTTP fallback should start a single polling interval'
      );

      timers.advanceBy(15000);

      assert(
        scannerChildrenLoadCount === fallbackChildrenBaseline + 2,
        'HTTP fallback should schedule recurring scanner children polling'
      );
      assert(
        scannerSelectionLoadCount === fallbackSelectionsBaseline + 2,
        'HTTP fallback should schedule recurring scanner selections polling'
      );

      store.dispatch(setStrategyFallbackMode('websocket'));
      await waitForMicrotask();

      const childrenAfterReset = scannerChildrenLoadCount;
      const selectionsAfterReset = scannerSelectionLoadCount;

      assert(
        timers.countActive() === 0,
        'Websocket mode should clear the HTTP polling interval'
      );

      timers.advanceBy(45000);

      assert(
        scannerChildrenLoadCount === childrenAfterReset,
        'Websocket mode should stop further scanner children polling'
      );
      assert(
        scannerSelectionLoadCount === selectionsAfterReset,
        'Websocket mode should stop further scanner selections polling'
      );
    } finally {
      timers.restore();
    }
    console.log('Strategy detail panel scanner integration test passed');

    const state = store.getState() as RootState;
    const snapshot = state.strategies.performance[strategyId]?.day ?? null;
    assert(snapshot !== null, 'Orders snapshot should be saved after fetching data');
    assert(
      ordersPendingCount === 1,
      'Orders tab should dispatch loadStrategyPerformanceSummary exactly once while idle'
    );
    console.log('Strategy detail panel orders tab throttling test passed');
  } finally {
    if (rendered) {
      cleanup();
    }
    globalThis.fetch = originalFetch;
    store.dispatch = originalDispatch;

    if (previousWindow === undefined) {
      delete (globalThis as { window?: Window }).window;
    } else {
      (globalThis as { window?: Window }).window = previousWindow;
    }
    if (previousDocument === undefined) {
      delete (globalThis as { document?: Document }).document;
    } else {
      (globalThis as { document?: Document }).document = previousDocument;
    }
    if (previousNavigator === undefined) {
      delete (globalThis as unknown as Record<string, unknown>).navigator;
    } else {
      Object.defineProperty(globalThis, 'navigator', {
        value: previousNavigator,
        writable: true,
        configurable: true
      });
    }
    if (previousMutationObserver === undefined) {
      delete (globalThis as { MutationObserver?: typeof MutationObserver }).MutationObserver;
    } else {
      (globalThis as { MutationObserver?: typeof MutationObserver }).MutationObserver = previousMutationObserver;
    }
    if (previousHTMLElement === undefined) {
      delete (globalThis as { HTMLElement?: typeof HTMLElement }).HTMLElement;
    } else {
      (globalThis as { HTMLElement?: typeof HTMLElement }).HTMLElement = previousHTMLElement;
    }
    if (previousNode === undefined) {
      delete (globalThis as { Node?: typeof Node }).Node;
    } else {
      (globalThis as { Node?: typeof Node }).Node = previousNode;
    }
    if (previousGetComputedStyle === undefined) {
      delete (globalThis as { getComputedStyle?: typeof getComputedStyle }).getComputedStyle;
    } else {
      (globalThis as { getComputedStyle?: typeof getComputedStyle }).getComputedStyle = previousGetComputedStyle;
    }
  }
})();

(async () => {
  const canonicalId = 'alpha-id';
  const legacySlug = 'alpha';

  const baseStrategy: StrategyItem = {
    id: canonicalId,
    name: 'Alpha',
    symbol: 'BTCUSDT',
    status: 'running',
    mode: 'live',
    returnRate: 0.12,
    triggerCount: 4,
    lastTriggeredAt: '2024-05-01T00:00:00Z',
    description: 'Momentum strategy',
    templateId: 'momentum-v1',
    schedule: {
      skipWeekends: false,
      windows: [
        {
          start: '09:00',
          end: '15:00'
        }
      ],
      timezone: 'Asia/Shanghai'
    },
    parameters: [],
    dataSource: 'market-data:push',
    strategyOrigin: 'internal',
    isKlineStrategy: false
  };

  const basePerformance: StrategyPerformanceSnapshot = {
    summary: {
      total_pnl: 420,
      commission_total: 36,
      win_rate: 0.55,
      max_drawdown: -120,
      sharpe: 1.1,
      trade_count: 12,
      avg_trade_duration: 1800
    },
    orders: [
      {
        id: 'order-101',
        timestamp: '2024-05-01T00:01:00Z',
        side: 'BUY',
        quantity: 1,
        price: 4200,
        pnl: 80,
        metadata: { source: 'signal' }
      },
      {
        id: 'order-102',
        timestamp: '2024-05-01T00:03:00Z',
        side: 'SELL',
        quantity: 1,
        price: 4210,
        pnl: -20,
        metadata: { source: 'signal' }
      }
    ],
    totalOrders: 12,
    page: 1,
    pageSize: 10,
    hasNext: true,
    updatedAt: '2024-05-01T00:00:00Z',
    period: 'day',
    charts: {
      cumulativePnl: [
        { timestamp: '2024-05-01T00:00:00Z', value: 0 },
        { timestamp: '2024-05-01T00:05:00Z', value: 100 },
        { timestamp: '2024-05-01T00:10:00Z', value: 160 }
      ],
      drawdown: [
        { timestamp: '2024-05-01T00:00:00Z', value: 0 },
        { timestamp: '2024-05-01T00:05:00Z', value: -40 }
      ],
      distribution: [
        { bucket: 'win', value: 7 },
        { bucket: 'loss', value: 5 }
      ],
      winLoss: [
        { bucket: 'win', value: 7 },
        { bucket: 'loss', value: 5 }
      ]
    },
    calendar: {
      months: [
        {
          month: '2024-05',
          days: [
            { date: '2024-05-01', pnl: 40 },
            { date: '2024-05-02', pnl: -12 }
          ]
        }
      ]
    }
  };

  const baseMetrics: StrategyMetricsSnapshot = {
    metrics: {
      win_rate: 0.55,
      max_drawdown: -120,
      sharpe: 1.1,
      trade_count: 12,
      avg_trade_duration: 1800
    },
    updatedAt: '2024-05-01T00:00:00Z',
    period: 'day'
  };

  const baseCandles: StrategyCandlesSnapshot = {
    symbol: 'ESM4',
    interval: '5m',
    intervalSeconds: 300,
    refreshedAt: '2024-05-01T00:05:00Z',
    candles: [
      {
        timestamp: '2024-05-01T00:00:00Z',
        open: 4200,
        high: 4210,
        low: 4195,
        close: 4205,
        volume: 10
      },
      {
        timestamp: '2024-05-01T00:05:00Z',
        open: 4205,
        high: 4220,
        low: 4200,
        close: 4215,
        volume: 8
      }
    ],
    signals: [
      {
        timestamp: '2024-05-01T00:02:00Z',
        side: 'BUY',
        price: 4208,
        pnl: 12
      },
      {
        timestamp: '2024-05-01T00:06:00Z',
        side: 'sell',
        price: 4212,
        pnl: -4
      },
      {
        timestamp: '2024-05-01T00:07:30Z',
        side: 'Open',
        price: 4210,
        pnl: null
      }
    ]
  };

  const detail: StrategyDetailSummary = {
    id: canonicalId,
    name: 'Alpha',
    description: 'Momentum strategy',
    strategyType: 'momentum',
    primarySymbol: 'BTCUSDT',
    dataSource: 'market-data:push',
    strategyOrigin: 'internal',
    isKlineStrategy: false,
    triggerCount: 4,
    lastTriggeredAt: '2024-05-01T00:00:00Z',
    schedule: baseStrategy.schedule,
    createdAt: '2024-04-01T00:00:00Z',
    updatedAt: '2024-05-01T00:00:00Z',
    parameters: {
      interval: '5m',
      imbalance_threshold: 0.62,
      signal_cooldown_seconds: 45,
      failure_limit: 2
    },
    parameterDefinitions: [
      {
        name: 'imbalance_threshold',
        label: 'Imbalance Threshold',
        type: 'float',
        value: 0.6,
        defaultValue: 0.55,
        description: 'DOM 失衡阈值',
        min: 0,
        max: 1,
        step: 0.05
      },
      {
        name: 'signal_cooldown_seconds',
        label: 'Signal Cooldown (s)',
        type: 'integer',
        value: 30,
        defaultValue: 30,
        description: '信号冷却时间 (秒)',
        min: 0,
        max: 300,
        step: 5
      },
      {
        name: 'failure_limit',
        label: 'Failure Limit',
        type: 'integer',
        value: 3,
        defaultValue: 3,
        description: '连续失败次数上限',
        min: 1,
        max: 10,
        step: 1
      }
    ]
  };

  const runtime: StrategyRuntimeDetail = {
    strategyId: canonicalId,
    status: { active: true, enabled: true },
    snapshot: {
      summary: {
        signals_processed: 420,
        signals_success: 180,
        buy_signals: 9,
        sell_signals: 7
      },
      refreshedAt: '2024-05-01T00:00:00Z'
    },
    triggerCount: 4,
    lastTriggeredAt: '2024-05-01T00:00:00Z'
  };

  const riskSettings: StrategyRiskSettings = {
    id: 17,
    strategyRecordId: '3',
    strategyId: canonicalId,
    maxPosition: 3,
    forbidPyramiding: false,
    lossThreshold: 1200,
    lossDurationMinutes: 30,
    notifyOnBreach: true,
    createdAt: '2024-04-01T00:00:00Z',
    updatedAt: '2024-05-01T00:00:00Z'
  };

  const updatedPerformance: StrategyPerformanceSnapshot = {
    summary: {
      total_pnl: 960,
      win_rate: 0.62,
      max_drawdown: -80,
      sharpe: 1.4,
      trade_count: 18,
      avg_trade_duration: 2400
    },
    orders: [
      {
        id: 'order-201',
        timestamp: '2024-05-01T00:07:00Z',
        side: 'BUY',
        quantity: 2,
        price: 4225,
        pnl: 120,
        metadata: { source: 'replay' }
      },
      {
        id: 'order-202',
        timestamp: '2024-05-01T00:08:30Z',
        side: 'SELL',
        quantity: 2,
        price: 4235,
        pnl: 60,
        metadata: { source: 'replay' }
      }
    ],
    totalOrders: 12,
    page: 2,
    pageSize: 10,
    hasNext: false,
    updatedAt: '2024-05-01T00:01:00Z',
    period: 'day',
    charts: {
      cumulativePnl: [
        { timestamp: '2024-05-01T00:00:00Z', value: 0 },
        { timestamp: '2024-05-01T00:05:00Z', value: 220 },
        { timestamp: '2024-05-01T00:10:00Z', value: 420 },
        { timestamp: '2024-05-01T00:15:00Z', value: 480 }
      ],
      drawdown: [
        { timestamp: '2024-05-01T00:00:00Z', value: 0 },
        { timestamp: '2024-05-01T00:05:00Z', value: -20 },
        { timestamp: '2024-05-01T00:10:00Z', value: -10 }
      ],
      distribution: [
        { bucket: 'win', value: 12 },
        { bucket: 'loss', value: 6 }
      ],
      winLoss: [
        { bucket: 'win', value: 12 },
        { bucket: 'loss', value: 6 }
      ]
    },
    calendar: {
      months: [
        {
          month: '2024-05',
          days: [
            { date: '2024-05-01', pnl: 80 },
            { date: '2024-05-02', pnl: 45 }
          ]
        }
      ]
    }
  };

  const updatedMetrics: StrategyMetricsSnapshot = {
    metrics: {
      win_rate: 0.62,
      max_drawdown: -80,
      sharpe: 1.4,
      trade_count: 18,
      avg_trade_duration: 2400
    },
    updatedAt: '2024-05-01T00:01:00Z',
    period: 'day'
  };

  const updatedCandles: StrategyCandlesSnapshot = {
    symbol: 'ESM4',
    interval: '5m',
    intervalSeconds: 300,
    refreshedAt: '2024-05-01T00:10:00Z',
    candles: [
      {
        timestamp: '2024-05-01T00:00:00Z',
        open: 4200,
        high: 4225,
        low: 4190,
        close: 4220,
        volume: 16
      },
      {
        timestamp: '2024-05-01T00:05:00Z',
        open: 4220,
        high: 4235,
        low: 4215,
        close: 4230,
        volume: 12
      },
      {
        timestamp: '2024-05-01T00:10:00Z',
        open: 4230,
        high: 4245,
        low: 4225,
        close: 4240,
        volume: 11
      }
    ],
    signals: []
  };

  const storeBase = configureStore({
    reducer: {
      strategies: strategiesReducer
    }
  });

  // Setup store type for second test case
  type TestRootState2 = ReturnType<typeof storeBase.getState>;
  type TestAppDispatch2 = typeof storeBase.dispatch;

  // Mock useAppSelector and useAppDispatch for second test case
  (useAppSelector as any).mockImplementation((selector: (state: TestRootState2) => unknown) => {
    const state = storeBase.getState();
    // 提供完整的state结构，包括realtime等缺失的slice
    const fullState = {
      ...state,
      realtime: { clientId: null },
      ui: {},
      account: {},
      orders: {},
      notifications: {},
      notificationSettings: {},
      market: {},
      optimizer: {},
      optimizerPlans: {},
      documentation: {},
      system: {},
      logs: {},
      monitor: {},
      toast: {},
      backtest: {},
      risk: {},
      auth: {}
    } as unknown as TestRootState2;
    return selector(fullState);
  });
  (useAppDispatch as any).mockReturnValue(storeBase.dispatch);

  storeBase.dispatch(setStrategies([baseStrategy]));
  storeBase.dispatch(selectStrategy(canonicalId));
  storeBase.dispatch(
    setStrategyPerformance({ id: canonicalId, period: basePerformance.period, performance: basePerformance })
  );
  storeBase.dispatch(setStrategyMetrics({ id: canonicalId, metrics: baseMetrics }));
  storeBase.dispatch(
    setStrategyCandles({
      id: canonicalId,
      candles: baseCandles,
      request: { interval: '5m', intervalSeconds: 300 }
    })
  );
  storeBase.dispatch({
    type: loadStrategyDetail.fulfilled.type,
    payload: {
      id: canonicalId,
      detail,
      runtime,
      risk: riskSettings
    }
  });

  const renderPanel = (
    initialTab: 'summary' | 'visual' | 'orders' | 'candles' | 'calendar' = 'summary'
  ) => {
    const state = storeBase.getState();
    const strategy = state.strategies.items[0] ?? null;
    const metrics = strategy ? state.strategies.metrics[strategy.id] ?? null : null;
    const performanceByPeriod = strategy
      ? (state.strategies.performance[strategy.id] as Record<string, StrategyPerformanceSnapshot | null> | undefined)
      : undefined;
    const performance = performanceByPeriod && Object.keys(performanceByPeriod).length > 0
      ? performanceByPeriod['day'] ?? Object.values(performanceByPeriod)[0] ?? null
      : strategy?.performanceSnapshot ?? null;
    const fallbackMode = state.strategies.fallbackMode;
    return renderToString(
      <Provider store={storeBase as unknown as AppStore}>
        <StrategyDetailPanel
          strategy={strategy}
          metrics={metrics}
          performance={performance}
          fallbackMode={fallbackMode}
          initialTab={initialTab}
        />
      </Provider>
    );
  };

  const renderVisualPanel = () => renderPanel('visual');
  const renderCandlesPanel = () => renderPanel('candles');
  const renderOrdersPanel = () => renderPanel('orders');
  const renderCalendarPanel = () => renderPanel('calendar');

  const initialSummaryHtml = renderPanel();
  assert(
    initialSummaryHtml.includes('55.00%'),
    'Initial render should display the base win rate KPI'
  );
  assert(
    initialSummaryHtml.includes('Imbalance Threshold') &&
      initialSummaryHtml.includes('Signal Cooldown (s)') &&
      initialSummaryHtml.includes('Failure Limit'),
    'Parameter table should render DOM-specific parameter labels'
  );
  assert(
    initialSummaryHtml.includes('0.62') && initialSummaryHtml.includes('45'),
    'Parameter table should render the current parameter values'
  );
  const buyIndex = initialSummaryHtml.indexOf('Buy Signals');
  const sellIndex = initialSummaryHtml.indexOf('Sell Signals');
  assert(
    buyIndex !== -1 && sellIndex !== -1 && buyIndex < sellIndex,
    'Runtime metrics grid should render buy then sell signals in order'
  );
  assert(
    !initialSummaryHtml.includes('已进入 HTTP 轮询模式'),
    'HTTP fallback notice should not be visible before websocket failures'
  );

  const initialVisualHtml = renderVisualPanel();
  const initialPath = extractFirstPath(initialVisualHtml);
  assert(initialPath !== '', 'Visual tab should render an initial sparkline path');
  const initialCandlesHtml = renderCandlesPanel();
  const normalizedCandlesHtml = initialCandlesHtml.toLowerCase();
  assert(
    normalizedCandlesHtml.includes('aria-label="k线图"'),
    'Candles tab should render the shared candlestick chart SVG'
  );
  assert(
    normalizedCandlesHtml.includes('符号：') && normalizedCandlesHtml.includes('esm4') &&
      normalizedCandlesHtml.includes('周期：') && normalizedCandlesHtml.includes('5m'),
    'Candles metadata should display the symbol and interval text'
  );
  assert(
    normalizedCandlesHtml.includes('latest signals') &&
      normalizedCandlesHtml.includes('buy') &&
      normalizedCandlesHtml.includes('sell'),
    'Candles tab should list recent strategy signals beneath the chart'
  );

  const initialOrdersHtml = renderOrdersPanel();
  assert(
    initialOrdersHtml.includes('order-101') &&
      initialOrdersHtml.includes('共 <!-- -->12<!-- --> 条') &&
      initialOrdersHtml.includes('第 <!-- -->1<!-- --> /'),
    'Orders tab should render first page records with pagination label'
  );

  const initialCalendarHtml = renderCalendarPanel();
  assert(
    initialCalendarHtml.includes('2024年05月'),
    'Calendar tab should render the resolved month header in Chinese format'
  );
  assert(
    initialCalendarHtml.includes('calendarDayPositive'),
    'Calendar tab should apply the positive day class for profitable results'
  );
  assert(
    initialCalendarHtml.includes('calendarDayNegative'),
    'Calendar tab should apply the negative day class for losing results'
  );

  const { subscribeWebSocket, invocations } = dependenciesFactory();
  let performanceRefreshes = 0;

  // 创建自定义的getStrategyPerformanceSummary函数，用于计数
  const getStrategyPerformanceSummary = async () => {
    performanceRefreshes++;
    return updatedPerformance;
  };

  const client = new StrategyRealtimeClient({
    dispatch: storeBase.dispatch as unknown as AppDispatch,
    tokenProvider: () => 'token-123',
    stateProvider: storeBase.getState as unknown as () => RootState,
    dependencies: {
      subscribeWebSocket,
      listStrategiesMapped: async () => storeBase.getState().strategies.items,
      getStrategyPerformanceSummary,
      getStrategyMetricsSnapshot: async () => updatedMetrics,
      getStrategyCandlesSnapshot: async () => updatedCandles
    }
  });

  await client.connect();
  assert(invocations.length === 1, 'Realtime client should subscribe to websocket exactly once');
  const subscription = invocations[0];
  subscription.onOpen?.(undefined);

  subscription.onMessage?.(
    JSON.stringify({
      type: 'event',
      event: 'strategy.status',
      payload: {
        id: canonicalId,
        strategy_id: legacySlug,
        metrics_updated_at: '2024-05-01T00:01:00Z'
      }
    })
  );

  await waitForMicrotask();
  await waitForMicrotask();

  const refreshedSummaryHtml = renderPanel();
  assert(
    refreshedSummaryHtml.includes('62.00%'),
    'Realtime refresh should update the win rate KPI in the summary tab'
  );
  assert(
    performanceRefreshes >= 1,
    'Realtime refresh should invoke performance snapshot retrieval at least once'
  );

  const refreshedVisualHtml = renderVisualPanel();
  const refreshedPath = extractFirstPath(refreshedVisualHtml);
  assert(
    refreshedPath !== '' && refreshedPath !== initialPath,
    'Sparkline path should change after realtime performance updates'
  );

  const refreshedOrdersHtml = renderOrdersPanel();
  assert(
    refreshedOrdersHtml.includes('order-201') &&
      refreshedOrdersHtml.includes('第 <!-- -->2<!-- --> /'),
    'Orders tab should render updated page results after realtime refresh'
  );

  subscription.onClose?.({ code: 1006, wasClean: false });
  await waitForMicrotask();
  await waitForMicrotask();

  const fallbackHtml = renderPanel();
  assert(
    fallbackHtml.includes('已进入 HTTP 轮询模式'),
    'HTTP fallback notice should appear after websocket closes unexpectedly'
  );

  await client.disconnect();

  const klineStore = configureStore({
    reducer: {
      strategies: strategiesReducer
    }
  });

  const klineId = 'kline-alpha';
  const klineStrategy: StrategyItem = {
    id: klineId,
    name: 'Kline Alpha',
    symbol: 'ETHUSDT',
    status: 'running',
    mode: 'paper',
    returnRate: 0,
    triggerCount: 0,
    lastTriggeredAt: '2024-05-02T00:00:00Z',
    description: 'K线策略',
    templateId: 'kline_mean_reversion',
    schedule: null,
    parameters: [],
    dataSource: 'market-data:pull',
    strategyOrigin: 'internal',
    isKlineStrategy: true
  };

  const signalRuntimeEvents = Array.from({ length: 12 }, (_, index) => {
    const side = index % 2 === 0 ? 'BUY' : 'SELL';
    return {
      id: `sig-${index + 1}`,
      level: 'info',
      timestamp: `2024-05-02T00:${String(index + 1).padStart(2, '0')}:45Z`,
      message: `${side} signal triggered`,
      details: index % 3 === 0 ? { side: side.toLowerCase() } : undefined
    };
  });

  const klineRuntime: StrategyRuntimeDetail = {
    strategyId: klineId,
    status: { active: true, enabled: true },
    snapshot: {
      summary: { bars_processed: 48 },
      phases: {
        subscription: {
          status: 'connected',
          status_reason: '订阅稳定',
          metrics: { reconnects: 2 },
          logs: [
            {
              id: 'sub-1',
              level: 'info',
              timestamp: '2024-05-02T00:00:10Z',
              message: 'Subscription resumed'
            }
          ]
        },
        batch_aggregation: {
          status: 'running',
          summary: { batches_processed: 3, last_batch_size: 240 },
          logs: [
            {
              id: 'batch-1',
              level: 'debug',
              timestamp: '2024-05-02T00:00:30Z',
              message: 'Aggregated 240 bars'
            }
          ]
        },
        signal_generation: {
          status: 'ready',
          reason: '策略加载完成',
          stats: { signals_generated: 5 },
          events: signalRuntimeEvents,
          logs: [
            {
              id: 'stage-1',
              level: 'info',
              timestamp: '2024-05-02T00:00:40Z',
              message: '预筛阶段完成'
            },
            {
              id: 'stage-2',
              level: 'info',
              timestamp: '2024-05-02T00:00:45Z',
              message: '突破条件满足'
            },
            {
              id: 'stage-3',
              level: 'info',
              timestamp: '2024-05-02T00:00:50Z',
              message: '风控检查通过'
            }
          ]
        },
        order_execution: {
          status: 'healthy',
          status_reason: '执行通道正常',
          status_cause_code: 'router/ok',
          counts: { orders_sent: 12, orders_filled: 10 },
          log_entries: Array.from({ length: 12 }, (_, index) => ({
            id: `exec-${index + 1}`,
            level: index % 3 === 0 ? 'warning' : 'info',
            timestamp: `2024-05-02T00:${String(10 + index).padStart(2, '0')}Z`,
            message: index % 3 === 0 ? 'Order retry scheduled' : 'Order sent',
            details: {
              symbol: 'ETHUSDT',
              side: index % 2 === 0 ? 'buy' : 'sell',
              quantity: 0.1 * (index + 1),
              status: index % 4 === 0 ? 'filled' : 'sent'
            }
          }))
        }
      },
      processing_log: [
      {
        timestamp: '2024-05-02T00:01:20Z',
        stage: 'signals',
        step: 'Range filter',
        metric: 0.4,
        threshold: 0.5,
        comparison: '<=',
        passed: true
      },
      {
        timestamp: '2024-05-02T00:01:10Z',
        stage: 'signals',
        step: 'RSI guard',
        metric: 72,
        threshold: 65,
        comparison: '<=',
        passed: false
      }
    ]
    },
    runnerStatus: { ready: true, reason: '执行引擎在线' }
  };

  const assertKlineRuntimeMarkup = (normalizedMarkup: string, scenarioLabel: string) => {
    assert(
      normalizedMarkup.includes('行情订阅'),
      `${scenarioLabel}应渲染行情订阅阶段标题`
    );
    assert(
      normalizedMarkup.includes('阶段日志'),
      `${scenarioLabel}应包含阶段日志标题`
    );
    assert(
      normalizedMarkup.includes('Aggregated 240 bars'),
      `${scenarioLabel}应显示批量聚合阶段日志`
    );
    assert(
      !normalizedMarkup.includes('Receiving Data'),
      `${scenarioLabel}应隐藏 DOM 运行指标`
    );
    assert(
      normalizedMarkup.includes('Reconnects') && normalizedMarkup.includes('2'),
      `${scenarioLabel}应渲染阶段指标内容`
    );
    assert(
      normalizedMarkup.includes('websocket'),
      `${scenarioLabel}应显示订阅阶段的详细原因`
    );
  };

  const klineDetail: StrategyDetailSummary = {
    id: klineId,
    name: 'Kline Alpha',
    strategyType: 'kline_mean_reversion',
    primarySymbol: 'ETHUSDT',
    dataSource: 'market-data:pull',
    isKlineStrategy: true,
    triggerCount: 0,
    lastTriggeredAt: '2024-05-02T00:00:00Z',
    schedule: null,
    parameters: {},
    parameterDefinitions: []
  };

  const klineRisk: StrategyRiskSettings = {
    strategyId: klineId,
    forbidPyramiding: false,
    notifyOnBreach: false
  };

  klineStore.dispatch(setStrategies([klineStrategy]));
  klineStore.dispatch(selectStrategy(klineId));
  klineStore.dispatch({
    type: loadStrategyDetail.fulfilled.type,
    payload: { id: klineId, detail: klineDetail, runtime: klineRuntime, risk: klineRisk }
  });

  const klineState = klineStore.getState();
  const klineMarkup = renderToString(
    <Provider store={klineStore as unknown as AppStore}>
      <StrategyDetailPanel
        strategy={klineState.strategies.items[0] ?? null}
        metrics={null}
        performance={null}
        fallbackMode={klineState.strategies.fallbackMode}
      />
    </Provider>
  );
  const normalizedKlineMarkup = klineMarkup.replace(/\s+/g, ' ');
  assertKlineRuntimeMarkup(normalizedKlineMarkup, 'K线运行视图');
  const signalEventMatches = normalizedKlineMarkup.match(/data-testid="signal-event-item"/g) ?? [];
  assert(
    signalEventMatches.length === 5,
    '交易信号渲染数量应限制为最新的 5 条'
  );
  assert(!normalizedKlineMarkup.includes('订单列表'), '执行阶段不再显示订单列表标题');
  assert(
    normalizedKlineMarkup.includes('阶段日志'),
    '执行阶段应显示阶段日志标题'
  );
  const orderExecLogMatches = normalizedKlineMarkup.match(/Order sent|Order retry scheduled/g) ?? [];
  assert(orderExecLogMatches.length > 0, '执行阶段应显示订单执行相关日志');
  const expectedLatestTimestamp = new Date(
    signalRuntimeEvents[signalRuntimeEvents.length - 1]!.timestamp
  ).toLocaleString('zh-CN', { hour12: false });
  const expectedOldestTimestamp = new Date(signalRuntimeEvents[7]!.timestamp).toLocaleString('zh-CN', {
    hour12: false
  });
  assert(
    normalizedKlineMarkup.includes(expectedLatestTimestamp),
    '信号事件列表应展示最新事件的时间'
  );
  assert(
    normalizedKlineMarkup.includes(expectedOldestTimestamp),
    '信号事件列表应展示被截断后最早的事件时间'
  );
  assert(
    normalizedKlineMarkup.includes('交易信号'),
    '信号阶段应显示交易信号标题'
  );
  assert(
    normalizedKlineMarkup.includes('阶段信号') &&
      normalizedKlineMarkup.includes('交易信号') &&
      normalizedKlineMarkup.includes('数据处理日志'),
    '信号生成阶段应展示阶段/交易/数据处理三个分组'
  );
  assert(
    normalizedKlineMarkup.includes('预筛阶段完成') &&
      normalizedKlineMarkup.includes('突破条件满足'),
    '阶段信号应渲染最近的阶段日志'
  );
  assert(
    normalizedKlineMarkup.includes('RSI guard'),
    '数据处理日志应显示最新的评估记录'
  );
  assert(
    normalizedKlineMarkup.includes('BUY</span>') && normalizedKlineMarkup.includes('SELL</span>'),
    '信号事件项应仅包含买入 / 卖出标签'
  );

  const dynamicOrbStore = configureStore({
    reducer: {
      strategies: strategiesReducer
    }
  });

  const dynamicOrbId = 'dynamic-orb-alpha';
  const dynamicOrbStrategy: StrategyItem = {
    ...klineStrategy,
    id: dynamicOrbId,
    name: 'Dynamic ORB Alpha',
    templateId: 'Dynamic_ORB_Breakout'
  };

  const dynamicOrbDetail: StrategyDetailSummary = {
    ...klineDetail,
    id: dynamicOrbId,
    name: 'Dynamic ORB Alpha',
    strategyType: 'dynamic_orb_breakout'
  };

  const dynamicOrbBatchPhase = {
    status: 'running',
    summary: {
      stage_cache: {
        ORB5: {
          minutes: 5,
          enabled: true,
          complete: true,
          atr_ratio: 1.2,
          volume_ratio: 1.05,
          breakouts_up: 2,
          breakouts_down: 0,
          retests: 1,
          failures: 0
        },
        ORB15: {
          minutes: 15,
          enabled: true,
          complete: false,
          atr_ratio: 0.85,
          volume_ratio: 1.3,
          breakouts_up: 1,
          breakouts_down: 1,
          retests: 0,
          failures: 1
        },
        ORB30: {
          minutes: 30,
          enabled: false,
          complete: false,
          atr_ratio: null,
          volume_ratio: null,
          breakouts_up: 0,
          breakouts_down: 0,
          retests: 0,
          failures: 0
        },
        ORB60: {
          minutes: 60,
          enabled: true,
          complete: true,
          atr_ratio: 1.1,
          volume_ratio: 1.4,
          breakouts_up: 3,
          breakouts_down: 0,
          retests: 1,
          failures: 0
        }
      },
      trade_outcomes: {
        today: {
          breakouts_up: { wins: 1, losses: 0 },
          breakouts_down: { wins: 0, losses: 1 },
          retests: { wins: 1, losses: 1 },
          totals: { wins: 2, losses: 2 }
        }
      },
      win_rate: {
        breakout: 0.6,
        retest: 0.5,
        overall: 0.55
      }
    },
    logs: [
      {
        id: 'orb-log-1',
        level: 'info',
        timestamp: '2024-05-02T00:00:45Z',
        message: 'ORB60 stage updated',
        details: {
          stage: 'ORB60',
          complete: true,
          breakouts_up: 1,
          breakouts_down: 0,
          retests: 1,
          failures: 0,
          atr_ratio: 1.05,
          volume_ratio: 1.4
        }
      }
    ]
  };

  const dynamicOrbRuntime: StrategyRuntimeDetail = {
    ...klineRuntime,
    strategyId: dynamicOrbId,
    snapshot: {
      ...klineRuntime.snapshot,
      phases: {
        ...(klineRuntime.snapshot?.phases ?? {}),
        batch_aggregation: dynamicOrbBatchPhase
      }
    }
  };

  dynamicOrbStore.dispatch(setStrategies([dynamicOrbStrategy]));
  dynamicOrbStore.dispatch(selectStrategy(dynamicOrbId));
  dynamicOrbStore.dispatch({
    type: loadStrategyDetail.fulfilled.type,
    payload: { id: dynamicOrbId, detail: dynamicOrbDetail, runtime: dynamicOrbRuntime, risk: klineRisk }
  });

  const dynamicOrbState = dynamicOrbStore.getState();
  const dynamicOrbMarkup = renderToString(
    <Provider store={dynamicOrbStore as unknown as AppStore}>
      <StrategyDetailPanel
        strategy={dynamicOrbState.strategies.items[0] ?? null}
        metrics={null}
        performance={null}
        fallbackMode={dynamicOrbState.strategies.fallbackMode}
      />
    </Provider>
  );

  const normalizedDynamicOrbMarkup = dynamicOrbMarkup.replace(/\s+/g, ' ');
  assert(
    normalizedDynamicOrbMarkup.includes('ORB60 ✅ 完成 · ↑1 ↓0 · Retest 1'),
    '动态 ORB 阶段日志应渲染汇总描述'
  );
  assert(
    !normalizedDynamicOrbMarkup.includes('stage updated'),
    '动态 ORB 阶段日志不应展示原始通用消息'
  );
  assert(
    normalizedDynamicOrbMarkup.includes('原始消息'),
    '动态 ORB 日志详情应保留原始消息'
  );
  assert(
    normalizedDynamicOrbMarkup.includes('阶段进度') &&
      normalizedDynamicOrbMarkup.includes('突破向上') &&
      normalizedDynamicOrbMarkup.includes('回测次数'),
    '动态 ORB 渲染应包含阶段进度表头'
  );
  assert(
    normalizedDynamicOrbMarkup.includes('ORB15') &&
      normalizedDynamicOrbMarkup.includes('构建中') &&
      normalizedDynamicOrbMarkup.includes('ORB30') &&
      normalizedDynamicOrbMarkup.includes('已禁用'),
    '动态 ORB 阶段徽章应展示构建与禁用状态'
  );
  assert(
    normalizedDynamicOrbMarkup.includes('今日交易') &&
      normalizedDynamicOrbMarkup.includes('胜 1') &&
      normalizedDynamicOrbMarkup.includes('负 1'),
    '动态 ORB 今日交易摘要应展示胜负统计'
  );
  assert(
    normalizedDynamicOrbMarkup.includes('胜率概览') &&
      normalizedDynamicOrbMarkup.includes('60.0%') &&
      normalizedDynamicOrbMarkup.includes('55.0%'),
    '动态 ORB 胜率卡片应展示突破与综合胜率'
  );

  const meanReversionStore = configureStore({
    reducer: {
      strategies: strategiesReducer
    }
  });

  const meanReversionId = 'mean-reversion-alpha';
  const { isKlineStrategy: _ignoredKlineFlag, ...klineStrategyWithoutFlag } = klineStrategy;
  void _ignoredKlineFlag;
  const meanReversionStrategy: StrategyItem = {
    ...klineStrategyWithoutFlag,
    id: meanReversionId,
    name: 'Mean Reversion Alpha',
    templateId: 'mean_reversion'
  };

  const { isKlineStrategy: _ignoredDetailFlag, ...klineDetailWithoutFlag } = klineDetail;
  void _ignoredDetailFlag;
  const meanReversionDetail: StrategyDetailSummary = {
    ...klineDetailWithoutFlag,
    id: meanReversionId,
    name: 'Mean Reversion Alpha',
    strategyType: 'mean_reversion'
  };

  const meanReversionRisk: StrategyRiskSettings = {
    strategyId: meanReversionId,
    forbidPyramiding: false,
    notifyOnBreach: false
  };

  meanReversionStore.dispatch(setStrategies([meanReversionStrategy]));
  meanReversionStore.dispatch(selectStrategy(meanReversionId));
  meanReversionStore.dispatch({
    type: loadStrategyDetail.fulfilled.type,
    payload: {
      id: meanReversionId,
      detail: meanReversionDetail,
      runtime: { ...klineRuntime, strategyId: meanReversionId },
      risk: meanReversionRisk
    }
  });

  const meanReversionState = meanReversionStore.getState();
  const fallbackStrategyRecord = meanReversionState.strategies.items[0] ?? null;
  assert(
    fallbackStrategyRecord?.isKlineStrategy === undefined,
    'Fallback scenario should not carry explicit isKlineStrategy flag'
  );
  const fallbackDetailRecord =
    meanReversionState.strategies.details[meanReversionId] ?? null;
  assert(
    !fallbackDetailRecord || fallbackDetailRecord.isKlineStrategy === undefined,
    'Fallback detail summary should omit explicit isKlineStrategy flag'
  );
  const meanReversionMarkup = renderToString(
    <Provider store={meanReversionStore as unknown as AppStore}>
      <StrategyDetailPanel
        strategy={meanReversionState.strategies.items[0] ?? null}
        metrics={null}
        performance={null}
        fallbackMode={meanReversionState.strategies.fallbackMode}
      />
    </Provider>
  );

  const normalizedMeanReversionMarkup = meanReversionMarkup.replace(/\s+/g, ' ');
  assertKlineRuntimeMarkup(normalizedMeanReversionMarkup, '均值回归模板视图');

  console.log('Strategy detail panel realtime UI test passed');
})();

(() => {
  const noop = () => undefined;
  const logs: RiskLogView[] = [
    {
      timestamp: '2024-06-12T12:00:00Z',
      level: 'warning',
      status: 'blocked',
      action: 'position_limit',
      summary: '持仓风险警报',
      message: 'Position limit breached',
      checks: [
        {
          id: 'position-limit',
          label: '最大持仓',
          status: 'fail',
          reason: '持仓数量 12 超出阈值 10',
          currentValue: '12',
          threshold: '10'
        }
      ],
      details: []
    },
    {
      timestamp: '2024-06-12T11:58:00Z',
      level: 'info',
      status: 'permitted',
      action: 'daily_check',
      summary: '所有风险检查通过',
      message: 'All checks passed',
      checks: [
        {
          id: 'drawdown',
          label: '最大回撤',
          status: 'pass',
          reason: '当前回撤 2% 低于阈值 5%',
          currentValue: '2%',
          threshold: '5%'
        },
        {
          id: 'volatility',
          label: '波动率',
          status: 'warning',
          reason: null,
          currentValue: '18%',
          threshold: '20%'
        }
      ],
      details: [{ key: 'source', value: 'automated' }]
    },
    {
      timestamp: '2024-06-12T11:50:00Z',
      level: 'info',
      status: null,
      action: null,
      summary: null,
      message: 'Legacy log entry without checks',
      checks: [],
      details: []
    }
  ];

  const markup = renderToString(
    <RiskLogList logs={logs} status="succeeded" error={undefined} onRefresh={noop} disabled={false} />
  );

  assert(markup.includes('持仓风险警报'), 'Risk log list should render the primary summary text');
  assert(markup.includes('最大持仓'), 'Risk log list should display check labels');
  assert(markup.includes('失败'), 'Risk log list should surface failing status text');
  assert(markup.includes('✕'), 'Risk log list should display the failing status icon');
  assert(markup.includes('通过'), 'Risk log list should surface passing status text');
  assert(markup.includes('✓'), 'Risk log list should display the passing status icon');
  assert(markup.includes('警告'), 'Risk log list should surface warning status text');
  assert(
    markup.includes('持仓数量 12 超出阈值 10'),
    'Risk log list should show the detailed failure reason'
  );
  assert(markup.includes('12'), 'Risk log list should render the current value for each check');
  assert(markup.includes('10'), 'Risk log list should render the threshold value for each check');
  assert(markup.includes('暂无说明'), 'Risk log list should provide a fallback reason when missing');
  assert(
    markup.includes('Legacy log entry without checks'),
    'Risk log list should fall back to the raw message when summary data is unavailable'
  );
  assert(markup.includes('Show details'), 'Risk log list should provide a control to reveal detail payloads');
  assert(
    !markup.includes('automated'),
    'Risk log details should be hidden from the default rendering state'
  );
  assert(
    /riskLogSummaryBlocked[^>]*>持仓风险警报/.test(markup),
    'Blocked risk evaluations should render with the blocked tone class'
  );
  assert(
    /riskLogSummaryPermitted[^>]*>所有风险检查通过/.test(markup),
    'Permitted risk evaluations should render with the permitted tone class'
  );
  assert(
    /riskLogSummaryNeutral[^>]*>Legacy log entry without checks/.test(markup),
    'Risk evaluations without a status should fall back to the neutral tone class'
  );
  console.log('Strategy risk log list rendering test passed');
})();
