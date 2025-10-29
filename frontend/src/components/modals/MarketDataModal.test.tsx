import React from 'react';
import { Provider } from 'react-redux';
import { configureStore } from '@reduxjs/toolkit';
import { cleanup, fireEvent, render, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { JSDOM } from 'jsdom';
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

const docWithLegacyEvents = window.document as typeof window.document & {
  attachEvent?: ((type: string, listener: EventListener) => void) | undefined;
  detachEvent?: ((type: string, listener: EventListener) => void) | undefined;
};
docWithLegacyEvents.attachEvent ??= () => undefined;
docWithLegacyEvents.detachEvent ??= () => undefined;

const inputPrototype = window.HTMLInputElement.prototype as typeof window.HTMLInputElement.prototype & {
  attachEvent?: ((type: string, listener: EventListener) => void) | undefined;
  detachEvent?: ((type: string, listener: EventListener) => void) | undefined;
};
inputPrototype.attachEvent ??= () => undefined;
inputPrototype.detachEvent ??= () => undefined;

const { marketBackfillRealtimeDependencies } = await import('../../services/marketBackfillRealtime');
const { default: MarketDataModal } = await import('./MarketDataModal');

interface FetchCall {
  url: string;
  init?: RequestInit;
}

interface DirectoryItem {
  symbol: string;
  data_type: string;
  sec_type: string;
  exchange: string;
}

const fetchCalls: FetchCall[] = [];
let directoryResponseItems: DirectoryItem[] = [];
let directoryPreferredSymbol: string | null = null;
let shouldFailRefreshRequest = false;

const mockDirectoryItems: DirectoryItem[] = [
  {
    symbol: 'ES',
    data_type: 'bar_1m',
    sec_type: 'FUT',
    exchange: 'CME'
  }
];

const refreshedDirectoryItems: DirectoryItem[] = [
  {
    symbol: 'CL',
    data_type: 'bar_1m',
    sec_type: 'FUT',
    exchange: 'NYMEX'
  }
];

const fallbackDirectoryItems: DirectoryItem[] = [
  {
    symbol: 'NQ',
    data_type: 'bar_5m',
    sec_type: 'FUT',
    exchange: 'CME'
  }
];

directoryResponseItems = mockDirectoryItems;

const createJsonResponse = (payload: unknown) => ({
  ok: true,
  status: 200,
  json: async () => payload,
  text: async () => JSON.stringify(payload)
});

(globalThis as unknown as Record<string, unknown>).fetch = async (
  input: RequestInfo | URL,
  init?: RequestInit
) => {
  const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : '';
  fetchCalls.push({ url, init });
  if (url.includes('/data/market/catalog/refresh')) {
    if (shouldFailRefreshRequest) {
      return {
        ok: false,
        status: 500,
        json: async () => ({}),
        text: async () => '{}'
      };
    }
    return createJsonResponse({ items: refreshedDirectoryItems, preferred_symbol: 'CL' });
  }
  if (url.includes('/data/market/ranges') && url.includes('symbol=')) {
    return createJsonResponse({ items: [] });
  }
  if (url.includes('/data/market/ranges')) {
    const payload: Record<string, unknown> = { items: directoryResponseItems };
    if (directoryPreferredSymbol) {
      payload.preferred_symbol = directoryPreferredSymbol;
    }
    return createJsonResponse(payload);
  }
  if (url.includes('/data/market/backfill/history')) {
    return createJsonResponse({
      job: {
        id: 'job-12345',
        executed: false,
        progress: { percent: 5, status: 'queued', message: '等待排队' }
      }
    });
  }
  return createJsonResponse({});
};

type Assertion = (condition: unknown, message: string) => asserts condition;

const assert: Assertion = (condition, message) => {
  if (!condition) {
    throw new Error(message);
  }
};

const store = configureStore({
  reducer: {
    auth: () => ({ token: 'test-token' }),
    market: (
      state = {
        symbols: [
          {
            symbol: 'ES',
            secType: 'FUT',
            exchange: 'CME',
            currency: 'USD',
            name: 'E-mini S&P'
          }
        ]
      }
    ) => state
  }
});

const originalSubscribeWebSocket = marketBackfillRealtimeDependencies.subscribeWebSocket;
let progressHandlers: { onMessage?: (data: string) => void } = {};
let subscriptionDisposed = false;

marketBackfillRealtimeDependencies.subscribeWebSocket = ((options) => {
  progressHandlers = { onMessage: options.onMessage ?? undefined };
  const subscription = {
    send: () => true,
    isOpen: () => true,
    dispose: () => {
      subscriptionDisposed = true;
    }
  };
  setTimeout(() => {
    options.onOpen?.(new window.Event('open'));
  }, 0);
  return subscription;
}) as typeof originalSubscribeWebSocket;

await (async () => {
  fetchCalls.length = 0;
  directoryResponseItems = mockDirectoryItems;
  directoryPreferredSymbol = null;
  shouldFailRefreshRequest = false;
  progressHandlers = {};
  subscriptionDisposed = false;
  const renderResult = render(
    <Provider store={store}>
      <MarketDataModal open onClose={() => undefined} />
    </Provider>
  );
  const user = userEvent.setup({ document: window.document });

  await waitFor(() => {
    const trigger = Array.from(document.querySelectorAll('button')).find((element) =>
      element.textContent?.includes('补录')
    ) as HTMLButtonElement | undefined;
    if (!trigger) {
      throw new Error('Backfill button should be rendered');
    }
    if (trigger.disabled) {
      throw new Error('Backfill button should become enabled after initial load');
    }
  });

  const backfillButton = Array.from(document.querySelectorAll('button')).find((element) =>
    element.textContent?.includes('补录')
  ) as HTMLButtonElement | undefined;
  assert(backfillButton, 'Backfill button should exist before opening confirmation');
  await user.click(backfillButton);

  const intervalSelect = (await waitFor(() => {
    const element = Array.from(document.querySelectorAll('select')).find((item) => item.value === '1m');
    if (!element) {
      throw new Error('Interval select should appear in confirmation modal');
    }
    return element;
  })) as HTMLSelectElement;
  const durationInput = (await waitFor(() => {
    const input = document.querySelector('input[type="number"]') as HTMLInputElement | null;
    if (!input) {
      throw new Error('Duration input should be present in confirmation modal');
    }
    return input;
  })) as HTMLInputElement;

  await user.selectOptions(intervalSelect, '5m');
  await user.type(durationInput, '{Control>}a{/Control}3');

  await waitFor(() => {
    const hint = document.querySelector('.windowHint');
    if (!hint || !hint.textContent?.includes('3 年')) {
      throw new Error('Duration hint should reflect updated years');
    }
  });

  const confirmButton = Array.from(document.querySelectorAll('button')).find((element) =>
    element.textContent?.includes('确认')
  ) as HTMLButtonElement | undefined;
  assert(confirmButton, 'Confirmation button should exist');
  fireEvent.click(confirmButton);

  await waitFor(() => {
    const backfillCall = fetchCalls.find((call) => call.url.includes('/data/market/backfill/history'));
    if (!backfillCall) {
      throw new Error('Backfill request was not dispatched');
    }
    const body = backfillCall.init?.body ?? null;
    assert(typeof body === 'string', 'Backfill request body should be JSON encoded');
    const parsed = JSON.parse(body as string) as Record<string, unknown>;
    if (parsed.timeframe !== 'bar_5m') {
      throw new Error(`Expected timeframe bar_5m, received ${String(parsed.timeframe)}`);
    }
    if (parsed.duration_years !== 3) {
      throw new Error(`Expected duration_years 3, received ${String(parsed.duration_years)}`);
    }
  });

  await waitFor(() => {
    if (typeof progressHandlers.onMessage !== 'function') {
      throw new Error('Expected progress subscription to be created');
    }
  });

  await waitFor(() => {
    const progressContainer = document.querySelector('[data-testid="backfill-progress"]');
    if (!progressContainer) {
      throw new Error('Progress container should be rendered after submission');
    }
    if (!progressContainer.textContent?.includes('5%')) {
      throw new Error('Initial progress should reflect payload percent');
    }
  });

  if (!intervalSelect.disabled) {
    throw new Error('Interval selector should be disabled while waiting for completion');
  }
  if (!durationInput.disabled) {
    throw new Error('Duration input should be disabled while waiting for completion');
  }

  const waitingButton = Array.from(document.querySelectorAll('button')).find((element) =>
    element.textContent?.includes('等待完成')
  );
  if (!waitingButton) {
    throw new Error('Confirmation button should reflect waiting state');
  }

  if (progressHandlers.onMessage) {
    progressHandlers.onMessage(
      JSON.stringify({
        type: 'event',
        event: 'market_data.backfill.progress',
        payload: {
          job: {
            id: 'job-12345',
            executed: false,
            progress: { percent: 45, status: 'processing', message: '进行中' }
          }
        }
      })
    );
  }

  await waitFor(() => {
    const progressContainer = document.querySelector('[data-testid="backfill-progress"]');
    if (!progressContainer) {
      throw new Error('Progress container should remain visible during updates');
    }
    if (!progressContainer.textContent?.includes('45%')) {
      throw new Error('Progress should update based on websocket events');
    }
  });

  if (progressHandlers.onMessage) {
    progressHandlers.onMessage(
      JSON.stringify({
        type: 'event',
        event: 'market_data.backfill.progress',
        payload: {
          job: {
            id: 'job-12345',
            executed: true,
            progress: { percent: 100, status: 'done', message: '完成' }
          }
        }
      })
    );
  }

  await waitFor(() => {
    const progressContainer = document.querySelector('[data-testid="backfill-progress"]');
    if (progressContainer) {
      throw new Error('Progress container should disappear after completion');
    }
    const confirmInput = document.querySelector('input[type="number"]');
    if (confirmInput) {
      throw new Error('Confirmation modal should close after completion');
    }
  });

  await waitFor(() => {
    const refreshCall = fetchCalls.find(
      (call) => call.url.includes('/data/market/ranges') && call.url.includes('refresh=true')
    );
    if (!refreshCall) {
      throw new Error('Expected coverage refresh after job completion');
    }
  });

  await waitFor(() => {
    if (!subscriptionDisposed) {
      throw new Error('Progress subscription should be disposed after completion');
    }
  });

  renderResult.unmount();
  await cleanup();
})();

console.log('MarketDataModal interval and duration interaction test passed');

await (async () => {
  fetchCalls.length = 0;
  directoryResponseItems = mockDirectoryItems;
  directoryPreferredSymbol = null;
  shouldFailRefreshRequest = false;
  progressHandlers = {};
  subscriptionDisposed = false;
  const renderResult = render(
    <Provider store={store}>
      <MarketDataModal open onClose={() => undefined} />
    </Provider>
  );
  const user = userEvent.setup({ document: window.document });

  await waitFor(() => {
    const select = document.getElementById('market-data-symbol') as HTMLSelectElement | null;
    if (!select) {
      throw new Error('Symbol selector should be rendered');
    }
    if (select.value !== 'ES') {
      throw new Error('Initial symbol should be ES');
    }
  });

  const refreshButton = Array.from(document.querySelectorAll('button')).find((element) =>
    element.textContent?.includes('刷新目录')
  ) as HTMLButtonElement | undefined;
  if (!refreshButton) {
    throw new Error('Refresh button should exist');
  }

  await user.click(refreshButton);

  await waitFor(() => {
    const postCall = fetchCalls.find((call) => call.url.includes('/data/market/catalog/refresh'));
    if (!postCall) {
      throw new Error('Refresh request should be issued');
    }
    if ((postCall.init?.method ?? 'GET').toUpperCase() !== 'POST') {
      throw new Error('Refresh request should use POST method');
    }
  });

  await waitFor(() => {
    const select = document.getElementById('market-data-symbol') as HTMLSelectElement | null;
    if (!select) {
      throw new Error('Symbol selector should remain rendered');
    }
    const options = Array.from(select.options).map((option) => option.value);
    if (!options.includes('CL')) {
      throw new Error('Refreshed directory options should include CL');
    }
    if (select.value !== 'CL') {
      throw new Error('Selected symbol should update to refreshed entry');
    }
  });

  renderResult.unmount();
  await cleanup();
})();

console.log('MarketDataModal directory refresh test passed');

await (async () => {
  fetchCalls.length = 0;
  directoryResponseItems = mockDirectoryItems;
  directoryPreferredSymbol = null;
  shouldFailRefreshRequest = true;
  progressHandlers = {};
  subscriptionDisposed = false;

  const renderResult = render(
    <Provider store={store}>
      <MarketDataModal open onClose={() => undefined} />
    </Provider>
  );
  const user = userEvent.setup({ document: window.document });

  const select = (await waitFor(() => {
    const element = document.getElementById('market-data-symbol') as HTMLSelectElement | null;
    if (!element) {
      throw new Error('Symbol selector should be rendered');
    }
    return element;
  })) as HTMLSelectElement;

  if (select.value !== 'ES') {
    throw new Error('Initial symbol should be ES');
  }

  directoryResponseItems = fallbackDirectoryItems;
  directoryPreferredSymbol = 'NQ';

  const refreshButton = Array.from(document.querySelectorAll('button')).find((element) =>
    element.textContent?.includes('刷新目录')
  ) as HTMLButtonElement | undefined;
  if (!refreshButton) {
    throw new Error('Refresh button should exist');
  }

  const initialDirectoryCalls = fetchCalls.filter(
    (call) => call.url.includes('/data/market/ranges') && !call.url.includes('symbol=')
  ).length;

  await user.click(refreshButton);

  await waitFor(() => {
    const refreshIndex = fetchCalls.findIndex((call) => call.url.includes('/data/market/catalog/refresh'));
    if (refreshIndex === -1) {
      throw new Error('Refresh request should be issued');
    }
    const fallbackCall = fetchCalls.find(
      (call, index) =>
        index > refreshIndex &&
        call.url.includes('/data/market/ranges') &&
        !call.url.includes('symbol=') &&
        (call.init?.method ?? 'GET').toUpperCase() === 'GET'
    );
    if (!fallbackCall) {
      throw new Error('Fallback directory request should follow failed refresh');
    }
    const directoryCalls = fetchCalls.filter(
      (call) => call.url.includes('/data/market/ranges') && !call.url.includes('symbol=')
    ).length;
    if (directoryCalls <= initialDirectoryCalls) {
      throw new Error('Fallback directory request count should increase');
    }
  });

  await waitFor(() => {
    const symbolSelect = document.getElementById('market-data-symbol') as HTMLSelectElement | null;
    if (!symbolSelect) {
      throw new Error('Symbol selector should remain rendered after fallback');
    }
    const options = Array.from(symbolSelect.options).map((option) => option.value);
    if (!options.includes('NQ')) {
      throw new Error('Fallback directory options should include NQ');
    }
    if (symbolSelect.value !== 'NQ') {
      throw new Error('Selected symbol should update to fallback entry');
    }
  });

  shouldFailRefreshRequest = false;
  directoryResponseItems = mockDirectoryItems;
  directoryPreferredSymbol = null;

  renderResult.unmount();
  await cleanup();
})();

console.log('MarketDataModal directory refresh fallback test passed');

marketBackfillRealtimeDependencies.subscribeWebSocket = originalSubscribeWebSocket;
