import { cleanup, render } from '@testing-library/react';
import { Provider } from 'react-redux';
import { configureStore } from '@reduxjs/toolkit';
import backtestReducer, { handleStreamEvent } from '@store/slices/backtestSlice';
import authReducer, { setToken } from '@store/slices/authSlice';
import type { BacktestStreamEvent } from '../types';
import { useBacktestStream } from './useBacktestStream';
import type { WebSocketSubscription } from '@services/websocketHub';
import * as websocketHub from '@services/websocketHub';
import { JSDOM } from 'jsdom';
import { afterEach, describe, expect, it } from 'vitest';

const dom = new JSDOM('<!doctype html><html><body></body></html>');
Object.assign(globalThis as Record<string, unknown>, {
  window: dom.window,
  document: dom.window.document,
  HTMLElement: dom.window.HTMLElement,
  navigator: dom.window.navigator
});

type TestStore = ReturnType<typeof createTestStore>;

const createTestStore = () =>
  configureStore({
    reducer: {
      backtest: backtestReducer,
      auth: authReducer
    }
  });

const createEvent = (event: Partial<BacktestStreamEvent>): BacktestStreamEvent => ({
  runId: 'run-1',
  type: 'log',
  payload: { id: 'log-1', message: 'test', timestamp: new Date().toISOString() },
  receivedAt: Date.now(),
  ...event
});

const mockSubscribe = () => {
  (globalThis as {
    __ALGOTRADER_BACKTEST_SUBSCRIBE__?: typeof websocketHub.subscribeWebSocket;
  }).__ALGOTRADER_BACKTEST_SUBSCRIBE__ = (options) => {
    const subscription: WebSocketSubscription = {
      send: () => true,
      isOpen: () => true,
      dispose: () => {
        /* noop */
      }
    };
    const payload = JSON.stringify({
      event: 'log',
      runId: 'run-1',
      payload: { id: 'log-1', message: 'websocket message', timestamp: new Date().toISOString() }
    });
    queueMicrotask(() => {
      options.onOpen?.({ type: 'open' } as Event);
      options.onMessage?.(payload);
    });
    return subscription;
  };
};

const resetSubscribe = () => {
  delete (globalThis as {
    __ALGOTRADER_BACKTEST_SUBSCRIBE__?: typeof websocketHub.subscribeWebSocket;
  }).__ALGOTRADER_BACKTEST_SUBSCRIBE__;
};

const Harness = () => {
  useBacktestStream('run-1');
  return null;
};

const renderHarness = (store: TestStore) =>
  render(
    <Provider store={store}>
      <Harness />
    </Provider>
  );

const flushAsync = () => new Promise((resolve) => setTimeout(resolve, 0));

describe('useBacktestStream', () => {
  afterEach(() => {
    cleanup();
    resetSubscribe();
  });

  it('连接 WebSocket 并处理实时日志事件', async () => {
    const store = createTestStore();
    store.dispatch(setToken('token-123'));

    mockSubscribe();

    const view = renderHarness(store);
    await flushAsync();
    view.unmount();

    const state = store.getState();
    expect(state.backtest.stream.status).toBe('connected');
    expect(state.backtest.logsByRun['run-1']).toHaveLength(1);
  });

  it('处理心跳事件并更新时间戳', async () => {
    const store = createTestStore();
    store.dispatch(setToken('token-123'));

    mockSubscribe();

    const view = renderHarness(store);
    await flushAsync();

    const heartbeat: BacktestStreamEvent = createEvent({ type: 'heartbeat' });
    store.dispatch(handleStreamEvent(heartbeat));

    const state = store.getState();
    expect(typeof state.backtest.stream.lastHeartbeatAt).toBe('number');

    view.unmount();
  });
});
