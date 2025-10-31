import React from 'react';
import { Provider } from 'react-redux';
import { configureStore } from '@reduxjs/toolkit';
import { cleanup, render, waitFor } from '@testing-library/react';
import { JSDOM } from 'jsdom';
import useScannerChildren from './useScannerChildren';
import strategiesReducer, { setStrategyFallbackMode } from '@store/slices/strategiesSlice';
import type { AppStore } from '@store/index';

const dom = new JSDOM('<!doctype html><html><body></body></html>', { url: 'http://localhost/' });
const domWindow = dom.window;

const previousWindow = (globalThis as { window?: Window }).window;
const previousDocument = (globalThis as { document?: Document }).document;
const previousNavigator = (globalThis as { navigator?: Navigator }).navigator;
const previousHTMLElement = (globalThis as { HTMLElement?: typeof HTMLElement }).HTMLElement;
const previousNode = (globalThis as { Node?: typeof Node }).Node;

(globalThis as { window: Window }).window = domWindow as unknown as Window & typeof globalThis;
(globalThis as { document: Document }).document = domWindow.document;
(globalThis as { navigator: Navigator }).navigator = domWindow.navigator;
(globalThis as { HTMLElement: typeof HTMLElement }).HTMLElement = domWindow.HTMLElement;
(globalThis as { Node: typeof Node }).Node = domWindow.Node;

const assert = (condition: unknown, message: string): void => {
  if (!condition) {
    throw new Error(message);
  }
};

const installIntervalStub = (timerHost: Window & typeof globalThis) => {
  const originalSetInterval = timerHost.setInterval.bind(timerHost);
  const originalClearInterval = timerHost.clearInterval.bind(timerHost);
  let nextId = 1;
  const records = new Map<number, { callback: () => void }>();

  const fakeSetInterval = ((
    handler: TimerHandler,
    _timeout?: number,
    ...args: unknown[]
  ) => {
    if (typeof handler !== 'function') {
      throw new Error('Interval handler must be a function');
    }
    const id = nextId++;
    const callback = () => {
      (handler as (...innerArgs: unknown[]) => void)(...args);
    };
    records.set(id, { callback });
    return id as unknown as number;
  }) as unknown as typeof timerHost.setInterval;

  const fakeClearInterval: typeof timerHost.clearInterval = ((id: number | undefined) => {
    if (typeof id === 'number') {
      records.delete(id);
    }
  }) as typeof timerHost.clearInterval;

  timerHost.setInterval = fakeSetInterval;
  timerHost.clearInterval = fakeClearInterval;

  return {
    runAll() {
      for (const { callback } of Array.from(records.values())) {
        callback();
      }
    },
    countActive() {
      return records.size;
    },
    restore() {
      records.clear();
      timerHost.setInterval = originalSetInterval;
      timerHost.clearInterval = originalClearInterval;
    }
  };
};

const TestHarness: React.FC<{ strategyId: string }> = ({ strategyId }) => {
  useScannerChildren(strategyId, { pollIntervalMs: 1000 });
  return null;
};

(async () => {
  const store = configureStore({
    reducer: {
      strategies: strategiesReducer
    }
  });

  const originalDispatch = store.dispatch;
  let childrenLoads = 0;
  let selectionLoads = 0;

  let thunkInvocationCount = 0;

  store.dispatch = ((action: unknown) => {
    if (typeof action === 'function') {
      if (thunkInvocationCount % 2 === 0) {
        childrenLoads += 1;
      } else {
        selectionLoads += 1;
      }
      thunkInvocationCount += 1;
      const promise = Promise.resolve({ type: '__mock__', payload: null });
      (promise as unknown as { unwrap: () => Promise<null> }).unwrap = () => Promise.resolve(null);
      return promise;
    }
    return originalDispatch(action as never);
  }) as typeof store.dispatch;

  const timers = installIntervalStub(domWindow as unknown as Window & typeof globalThis);

  const { unmount } = render(
    <Provider store={store as unknown as AppStore}>
      <TestHarness strategyId="scanner-1" />
    </Provider>
  );

  try {
    await waitFor(() => {
      assert(childrenLoads >= 1, 'Initial render should fetch scanner children at least once');
      assert(selectionLoads >= 1, 'Initial render should fetch scanner selections at least once');
    });

    assert(childrenLoads === 1, 'Initial render should fetch scanner children once');
    assert(selectionLoads === 1, 'Initial render should fetch scanner selections once');

    store.dispatch(setStrategyFallbackMode('http-polling'));

    await waitFor(() => {
      assert(childrenLoads === 2, 'HTTP fallback should trigger immediate children refresh');
      assert(selectionLoads === 2, 'HTTP fallback should trigger immediate selections refresh');
      assert(timers.countActive() === 1, 'HTTP fallback should start polling interval');
    });

    timers.runAll();

    assert(childrenLoads === 3, 'Polling interval should refresh scanner children');
    assert(selectionLoads === 3, 'Polling interval should refresh scanner selections');

    store.dispatch(setStrategyFallbackMode('websocket'));

    await waitFor(() => {
      assert(timers.countActive() === 0, 'Websocket mode should clear polling interval');
    });

    timers.runAll();

    assert(childrenLoads === 3, 'Websocket mode should stop further children polling');
    assert(selectionLoads === 3, 'Websocket mode should stop further selections polling');

    console.log('useScannerChildren fallback polling test passed');
  } finally {
    unmount();
    cleanup();
    timers.restore();

    if (previousWindow === undefined) {
      delete (globalThis as { window?: Window }).window;
    } else {
      (globalThis as { window: Window }).window = previousWindow;
    }

    if (previousDocument === undefined) {
      delete (globalThis as { document?: Document }).document;
    } else {
      (globalThis as { document: Document }).document = previousDocument;
    }

    if (previousNavigator === undefined) {
      delete (globalThis as { navigator?: Navigator }).navigator;
    } else {
      (globalThis as { navigator: Navigator }).navigator = previousNavigator;
    }

    if (previousHTMLElement === undefined) {
      delete (globalThis as { HTMLElement?: typeof HTMLElement }).HTMLElement;
    } else {
      (globalThis as { HTMLElement: typeof HTMLElement }).HTMLElement = previousHTMLElement;
    }

    if (previousNode === undefined) {
      delete (globalThis as { Node?: typeof Node }).Node;
    } else {
      (globalThis as { Node: typeof Node }).Node = previousNode;
    }
  }
})();
