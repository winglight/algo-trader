import React from 'react';
import { Provider } from 'react-redux';
import { configureStore } from '@reduxjs/toolkit';
import { JSDOM } from 'jsdom';
import { cleanup, render, screen } from '@testing-library/react';
import strategiesReducer from '@store/slices/strategiesSlice';
import { loadStrategyTelemetry } from '@store/thunks/strategies';
import type { StrategyItem } from '@features/dashboard/types';
import { StrategyTelemetrySection } from '../StrategyDetailModal';

type StrategiesState = ReturnType<typeof strategiesReducer>;

type Assertion = (condition: unknown, message: string) => asserts condition;

const assert: Assertion = (condition, message) => {
  if (!condition) {
    throw new Error(message);
  }
};

const dom = new JSDOM('<!doctype html><html><body></body></html>', { url: 'http://localhost/' });
const { window } = dom;

(globalThis as unknown as Record<string, unknown>).window = window;
(globalThis as unknown as Record<string, unknown>).document = window.document;
(globalThis as unknown as Record<string, unknown>).navigator = window.navigator;
(globalThis as unknown as Record<string, unknown>).HTMLElement = window.HTMLElement;
(globalThis as unknown as Record<string, unknown>).Node = window.Node;
(globalThis as unknown as Record<string, unknown>).getComputedStyle = window.getComputedStyle.bind(window);
(globalThis as unknown as Record<string, unknown>).requestAnimationFrame =
  window.requestAnimationFrame?.bind(window) ?? ((cb: FrameRequestCallback) => setTimeout(() => cb(Date.now()), 16));
(globalThis as unknown as Record<string, unknown>).cancelAnimationFrame =
  window.cancelAnimationFrame?.bind(window) ?? ((id: number) => clearTimeout(id));

const strategyId = 'strategy-telemetry-demo';
const baseStrategy: StrategyItem = {
  id: strategyId,
  name: 'Telemetry Demo',
  symbol: 'ES',
  status: 'running',
  mode: 'live',
  returnRate: 0,
  enabled: true,
  active: true,
  tags: null,
  dataSource: 'market-data:push',
  filePath: null,
  strategyOrigin: 'internal',
  templateId: null,
  schedule: null,
  parameters: null,
  metricsSnapshot: null,
  performanceSnapshot: null,
  lastUpdatedAt: null,
  lastSignal: null,
  triggerCount: null,
  lastTriggeredAt: null
};

const refreshedAt = '2024-06-02T00:00:00Z';

const createStore = (options?: { telemetryDelayMs?: number }) => {
  const telemetryDelayMs = options?.telemetryDelayMs ?? 0;
  const initialStrategiesState: StrategiesState = {
    ...strategiesReducer(undefined, { type: '@@INIT' } as never),
    items: [baseStrategy],
    subscriptionStatuses: {
      [strategyId]: [
        {
          symbol: 'ES',
          interval: '1m',
          refreshedAt: '2024-06-01T12:00:00Z',
          subscribedAt: '2024-05-31T09:30:00Z'
        }
      ]
    },
    subscriptionStatusesStatus: { [strategyId]: 'succeeded' },
    signalTimeline: {
      [strategyId]: [
        {
          timestamp: '2024-06-01T12:30:00Z',
          side: 'buy',
          stage: 'signal',
          quantity: 2,
          notes: 'Breakout confirmed',
          risk: { result: 'ok' }
        }
      ]
    },
    signalTimelineStatus: { [strategyId]: 'succeeded' },
    processingLog: {
      [strategyId]: [
        {
          timestamp: '2024-06-01T12:45:00Z',
          step: 'Evaluate threshold',
          metric: 'RSI',
          comparison: '>=',
          threshold: 65,
          passed: true,
          stage: 'runtime',
          details: { window: 14 }
        }
      ]
    },
    processingLogStatus: { [strategyId]: 'succeeded' },
    telemetryRefreshedAt: { [strategyId]: refreshedAt }
  };

  const store = configureStore({
    reducer: { strategies: strategiesReducer },
    preloadedState: { strategies: initialStrategiesState }
  });

  const originalDispatch = store.dispatch;
  store.dispatch = ((action: unknown) => {
    if (typeof action === 'function') {
      const thunk = action as { typePrefix?: string; arg?: { strategyId: string } };
      if (thunk.typePrefix === loadStrategyTelemetry.typePrefix) {
        const arg = thunk.arg ?? { strategyId };
        const meta = { arg };
        originalDispatch({ type: loadStrategyTelemetry.pending.type, meta });
        const payload = {
          id: arg.strategyId,
          subscriptions: initialStrategiesState.subscriptionStatuses[arg.strategyId] ?? [],
          signals: initialStrategiesState.signalTimeline[arg.strategyId] ?? [],
          processingLog: initialStrategiesState.processingLog[arg.strategyId] ?? [],
          refreshedAt
        };
        const fulfilledAction = { type: loadStrategyTelemetry.fulfilled.type, payload, meta };
        const promise = new Promise<typeof fulfilledAction>((resolve) => {
          const dispatchFulfilled = () => {
            originalDispatch(fulfilledAction);
            resolve(fulfilledAction);
          };
          if (telemetryDelayMs > 0) {
            window.setTimeout(dispatchFulfilled, telemetryDelayMs);
          } else {
            dispatchFulfilled();
          }
        }) as Promise<typeof fulfilledAction> & { unwrap: () => Promise<typeof payload> };
        promise.unwrap = () =>
          new Promise<typeof payload>((resolve) => {
            if (telemetryDelayMs > 0) {
              window.setTimeout(() => resolve(payload), telemetryDelayMs);
            } else {
              resolve(payload);
            }
          });
        return promise;
      }
      return (thunk as (
        dispatch: typeof store.dispatch,
        getState: typeof store.getState,
        extra: unknown
      ) => unknown)(store.dispatch, store.getState, undefined);
    }
    return originalDispatch(action as never);
  }) as typeof store.dispatch;

  return store;
};

await (async () => {
  const store = createStore();
  const container = window.document.createElement('div');
  window.document.body.appendChild(container);

  render(
    <Provider store={store}>
      <StrategyTelemetrySection strategyId={strategyId} open />
    </Provider>,
    { container }
  );

  assert(screen.getByText('Subscription status'), 'Subscription panel should render');
  assert(screen.getByText('Signal timeline'), 'Signal timeline panel should render');
  assert(screen.getByText('Processing log'), 'Processing log panel should render');

  assert(screen.getByText('ES'), 'Subscription entry symbol should be visible');
  assert(screen.getByText('1m timeframe'), 'Subscription interval should be visible');
  assert(screen.getByText(`Updated ${refreshedAt}`), 'Telemetry refreshed timestamp should show');

  assert(screen.getByText('signal'), 'Signal stage should be rendered');
  assert(screen.getByText('buy'), 'Signal side should be rendered');
  assert(screen.getByText('qty 2'), 'Signal quantity should be rendered');

  assert(screen.getByText('Evaluate threshold'), 'Processing log step should be rendered');
  assert(screen.getByText('Metric'), 'Processing metric label should be rendered');

  cleanup();
})();

await (async () => {
  const store = createStore({ telemetryDelayMs: 25 });
  const container = window.document.createElement('div');
  window.document.body.appendChild(container);

  render(
    <Provider store={store}>
      <StrategyTelemetrySection strategyId={strategyId} open />
    </Provider>,
    { container }
  );

  const subscriptionSection = screen.getByText('Subscription status').closest('section');
  const listItemsBefore = subscriptionSection?.querySelectorAll('li').length ?? 0;

  const refreshButtons = screen.getAllByRole('button', { name: 'Refresh' });
  assert(refreshButtons.length > 0, 'Refresh buttons should be rendered');
  refreshButtons[0].click();

  const refreshingButtons = screen.getAllByRole('button', { name: 'Refreshing…' });
  assert(refreshingButtons.length > 0, 'Refresh button should enter loading state');

  const listItemsDuring = subscriptionSection?.querySelectorAll('li').length ?? 0;
  assert(
    listItemsDuring === listItemsBefore,
    'Subscription list should remain mounted while refreshing telemetry'
  );
  assert(
    !screen.queryByText('No active subscriptions.'),
    'Loading state should not show empty placeholder'
  );

  await new Promise((resolve) => setTimeout(resolve, 35));
  cleanup();
})();
