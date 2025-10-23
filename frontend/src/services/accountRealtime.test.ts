const assert = (condition: unknown, message: string): void => {
  if (!condition) {
    throw new Error(message);
  }
};

const globalContext = globalThis as typeof globalThis & {
  window?: Window & typeof globalThis;
  name?: string;
};

if (typeof globalContext.name !== 'string') {
  globalContext.name = '';
}
if (!globalContext.window) {
  globalContext.window = globalContext as Window & typeof globalThis;
}

import type { AnyAction } from '@reduxjs/toolkit';
import type { AppDispatch } from '@store/index';
import {
  AccountRealtimeClient,
  accountRealtimeDependencies
} from './accountRealtime.js';
import type {
  AccountPositionsPayload,
  AccountSummaryPayload,
  AccountSubscriptionStatus
} from './accountApi.js';

const originalDependencies = { ...accountRealtimeDependencies };

const restoreDependencies = () => {
  accountRealtimeDependencies.subscribeAccount = originalDependencies.subscribeAccount;
  accountRealtimeDependencies.unsubscribeAccount = originalDependencies.unsubscribeAccount;
  accountRealtimeDependencies.fetchAccountSummary = originalDependencies.fetchAccountSummary;
  accountRealtimeDependencies.fetchAccountPositions = originalDependencies.fetchAccountPositions;
  accountRealtimeDependencies.subscribeWebSocket = originalDependencies.subscribeWebSocket;
};

const createDispatch = () => {
  const actions: AnyAction[] = [];
  const dispatch: AppDispatch = ((action: AnyAction) => {
    actions.push(action);
    return action;
  }) as AppDispatch;
  return { actions, dispatch };
};

const setupFakeTimers = () => {
  const timers = new Map<number, () => void>();
  const intervals: TimerHandler[] = [];
  let nextId = 1;
  const windowRef = globalContext.window!;
  const originalSetTimeout = windowRef.setTimeout.bind(windowRef);
  const originalClearTimeout = windowRef.clearTimeout.bind(windowRef);
  const originalSetInterval = windowRef.setInterval.bind(windowRef);
  const originalClearInterval = windowRef.clearInterval.bind(windowRef);

  windowRef.setTimeout = ((callback: TimerHandler) => {
    if (typeof callback !== 'function') {
      throw new Error('Unsupported timer callback');
    }
    const id = nextId++;
    timers.set(id, () => {
      timers.delete(id);
      (callback as () => void)();
    });
    return id;
  }) as typeof window.setTimeout;

  windowRef.clearTimeout = ((id: number) => {
    timers.delete(id);
  }) as typeof window.clearTimeout;

  windowRef.setInterval = ((callback: TimerHandler) => {
    intervals.push(callback);
    return nextId++;
  }) as typeof window.setInterval;

  windowRef.clearInterval = (() => {
    /* noop */
  }) as typeof window.clearInterval;

  return {
    timers,
    intervals,
    restore() {
      windowRef.setTimeout = originalSetTimeout;
      windowRef.clearTimeout = originalClearTimeout;
      windowRef.setInterval = originalSetInterval;
      windowRef.clearInterval = originalClearInterval;
    }
  };
};

const offlineResult: { data: AccountSubscriptionStatus; serviceStatus: string } = {
  data: { status: 'offline', subscriptions: 0 },
  serviceStatus: 'Account unavailable'
};

// Test: offline response suppresses websocket and polling
{
  const { actions, dispatch } = createDispatch();
  const timers = setupFakeTimers();
  let client: AccountRealtimeClient | null = null;
  try {
    accountRealtimeDependencies.subscribeAccount = async () => offlineResult;
    accountRealtimeDependencies.fetchAccountSummary = async () => {
      throw new Error('Polling should not occur while offline');
    };
    accountRealtimeDependencies.fetchAccountPositions = async () => {
      throw new Error('Polling should not occur while offline');
    };
    accountRealtimeDependencies.subscribeWebSocket = () => {
      throw new Error('WebSocket should not open while account service is offline');
    };

    client = new AccountRealtimeClient({
      dispatch,
      tokenProvider: () => 'token',
      pollIntervalMs: 25
    });

    await client.connect();

    const offlineAction = actions.find(
      (action) =>
        action.type === 'realtime/setConnectionStatus' &&
        action.payload?.channel === 'account' &&
        action.payload?.status === 'offline'
    );
    assert(offlineAction, 'Client should dispatch offline status when service unavailable');
    await (client as unknown as { pollOnce: () => Promise<void> }).pollOnce();

    assert(
      timers.timers.size === 1,
      'Client should schedule a retry timer when service is offline'
    );
    assert(
      timers.intervals.length === 0,
      'Polling interval should remain disabled while service is offline'
    );
  } finally {
    if (client) {
      await client.disconnect();
    }
    const remainingTimers = timers.timers.size;
    restoreDependencies();
    timers.restore();
    assert(remainingTimers === 0, 'Disconnect should clear pending retry timers');
  }
}

// Test: service recovery re-enables websocket and polling
{
  const { actions, dispatch } = createDispatch();
  const timers = setupFakeTimers();
  const summaryPayload: AccountSummaryPayload = {
    account: 'DEMO',
    currency: 'USD',
    updated_at: '2024-05-01T00:00:00Z',
    fields: {},
    metrics: {}
  };
  const positionsPayload: AccountPositionsPayload = {
    account: 'DEMO',
    currency: 'USD',
    updated_at: '2024-05-01T00:00:00Z',
    positions: [],
    count: 0
  };
  let subscribeCalls = 0;
  let summaryCalls = 0;
  let positionsCalls = 0;
  let socketOpened = false;
  let client: AccountRealtimeClient | null = null;
  let resolveRecovery: (() => void) | null = null;
  const subscriptionRecovered = new Promise<void>((resolve) => {
    resolveRecovery = resolve;
  });

  try {
    accountRealtimeDependencies.subscribeAccount = async () => {
      subscribeCalls += 1;
      if (subscribeCalls === 1) {
        return offlineResult;
      }
      resolveRecovery?.();
      resolveRecovery = null;
      return { data: { status: 'subscribed', subscriptions: 1 }, serviceStatus: null };
    };
    accountRealtimeDependencies.unsubscribeAccount = async () => ({
      data: { status: 'unsubscribed', subscriptions: 0 },
      serviceStatus: null
    });
    accountRealtimeDependencies.fetchAccountSummary = async () => {
      summaryCalls += 1;
      return { data: summaryPayload, serviceStatus: null };
    };
    accountRealtimeDependencies.fetchAccountPositions = async () => {
      positionsCalls += 1;
      return { data: positionsPayload, serviceStatus: null };
    };
    accountRealtimeDependencies.subscribeWebSocket = (options) => {
      socketOpened = true;
      options.onOpen?.(new Event('open'));
      return {
        send: () => true,
        isOpen: () => true,
        dispose: () => {
          /* noop */
        }
      };
    };

    client = new AccountRealtimeClient({
      dispatch,
      tokenProvider: () => 'token',
      pollIntervalMs: 25
    });

    await client.connect();
    const retryEntry = timers.timers.entries().next().value as
      | [number, () => void]
      | undefined;
    if (!retryEntry) {
      throw new Error('Retry timer should be scheduled after offline response');
    }

    const [, retryCallback] = retryEntry;
    retryCallback();
    await subscriptionRecovered;
    await Promise.resolve();

    assert(socketOpened, 'Client should open WebSocket once service recovers');
    assert(subscribeCalls === 2, 'Client should retry subscription after offline response');

    const connectingAction = actions.find(
      (action) =>
        action.type === 'realtime/setConnectionStatus' &&
        action.payload?.channel === 'account' &&
        action.payload?.status === 'connecting'
    );
    assert(connectingAction, 'Client should transition to connecting when retry succeeds');

    await (client as unknown as { pollOnce: () => Promise<void> }).pollOnce();
    assert(summaryCalls === 1, 'Polling should resume when service is back online');
    assert(positionsCalls === 1, 'Polling should refresh positions after recovery');
  } finally {
    if (client) {
      await client.disconnect();
    }
    restoreDependencies();
    timers.restore();
  }
}

console.log('accountRealtime offline handling tests passed');

// Test: polling fallback performs immediate refresh to reduce latency
{
  const { dispatch } = createDispatch();
  const timers = setupFakeTimers();
  const summaryPayload: AccountSummaryPayload = {
    account: 'DEMO',
    currency: 'USD',
    updated_at: '2024-05-01T00:00:00Z',
    fields: {},
    metrics: {}
  };
  const positionsPayload: AccountPositionsPayload = {
    account: 'DEMO',
    currency: 'USD',
    updated_at: '2024-05-01T00:00:00Z',
    positions: [],
    count: 0
  };
  let summaryCalls = 0;
  let positionsCalls = 0;
  let client: AccountRealtimeClient | null = null;
  let pollCompletedResolve: (() => void) | null = null;

  const awaitPollCompletion = () =>
    new Promise<void>((resolve) => {
      pollCompletedResolve = resolve;
    });

  try {
    accountRealtimeDependencies.subscribeAccount = async () => ({
      data: { status: 'subscribed', subscriptions: 1 },
      serviceStatus: null
    });
    accountRealtimeDependencies.fetchAccountSummary = async () => {
      summaryCalls += 1;
      return { data: summaryPayload, serviceStatus: null };
    };
    accountRealtimeDependencies.fetchAccountPositions = async () => {
      positionsCalls += 1;
      pollCompletedResolve?.();
      pollCompletedResolve = null;
      return { data: positionsPayload, serviceStatus: null };
    };
    accountRealtimeDependencies.subscribeWebSocket = (options) => {
      options.onOpen?.(new Event('open'));
      return {
        send: () => true,
        isOpen: () => true,
        dispose: () => {
          /* noop */
        }
      };
    };

    client = new AccountRealtimeClient({
      dispatch,
      tokenProvider: () => 'token',
      pollIntervalMs: 25
    });

    await client.connect();
    const pollCompleted = awaitPollCompletion();
    (client as unknown as { startPolling: () => void }).startPolling();
    await pollCompleted;

    assert(summaryCalls === 1, 'Polling fallback should refresh account summary immediately');
    assert(positionsCalls === 1, 'Polling fallback should refresh positions immediately');
    assert(timers.intervals.length === 1, 'Polling fallback should schedule periodic refreshes');
  } finally {
    if (client) {
      await client.disconnect();
    }
    restoreDependencies();
    timers.restore();
  }
}

console.log('accountRealtime polling fallback tests passed');
