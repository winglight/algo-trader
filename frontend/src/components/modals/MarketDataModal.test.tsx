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
  path?: string;
  size_bytes?: number;
  record_count?: number;
  updated_at?: string;
}

const fetchCalls: FetchCall[] = [];
let directoryResponseItems: DirectoryItem[] = [];
let directoryPreferredSymbol: string | null = null;
let shouldFailRefreshRequest = false;

interface RangePayload {
  items: Array<Record<string, unknown>>;
  last_refreshed?: string;
}

const initialSymbolRangeResponse: RangePayload = {
  items: [
    {
      symbol: 'ES',
      data_type: 'bar_1m',
      start: '2023-01-01T00:00:00Z',
      end: '2023-01-01T01:00:00Z',
      total_size: 4096,
      record_count: 600,
      metadata: { records: 600, updated_at: '2023-01-02T01:00:00Z' }
    },
    {
      symbol: 'ES',
      data_type: 'dom_depth',
      path: '/cache/dom/ES/20230101T010000Z-20230101T013000Z.parquet',
      size_bytes: 8192,
      record_count: 300,
      metadata: { stats: { records: 300 }, lastModified: '2023-01-02T02:00:00Z' }
    }
  ],
  last_refreshed: '2023-01-02T03:00:00Z'
};

const refreshedSymbolRangeResponse: RangePayload = {
  items: [
    {
      symbol: 'ES',
      data_type: 'bar_1m',
      start: '2023-01-01T00:00:00Z',
      end: '2023-01-01T02:00:00Z',
      total_size: 8192,
      record_count: 1_200,
      metadata: { records: 1_200, updated_at: '2023-01-02T04:00:00Z' }
    },
    {
      symbol: 'ES',
      data_type: 'dom_depth',
      path: '/cache/dom/ES/20230101T020000Z-20230101T023000Z.parquet',
      size_bytes: 16_384,
      record_count: 600,
      metadata: { stats: { records: 600 }, lastModified: '2023-01-02T05:00:00Z' }
    }
  ],
  last_refreshed: '2023-01-02T05:30:00Z'
};

let symbolRangeResponse: RangePayload = initialSymbolRangeResponse;

const mockDirectoryItems: DirectoryItem[] = [
  {
    symbol: 'ES',
    data_type: 'bar_1m',
    sec_type: 'FUT',
    exchange: 'CME',
    path: '/cache/bars/ES/20230101/segment.parquet',
    size_bytes: 4096,
    record_count: 600,
    updated_at: '2023-01-02T01:00:00Z'
  }
];

const refreshedDirectoryItems: DirectoryItem[] = [
  {
    symbol: 'CL',
    data_type: 'bar_1m',
    sec_type: 'FUT',
    exchange: 'NYMEX',
    path: '/cache/bars/CL/20230101/segment.parquet',
    size_bytes: 2_048,
    record_count: 480,
    updated_at: '2023-01-03T01:00:00Z'
  }
];

const fallbackDirectoryItems: DirectoryItem[] = [
  {
    symbol: 'NQ',
    data_type: 'bar_5m',
    sec_type: 'FUT',
    exchange: 'CME',
    path: '/cache/bars/NQ/20230101/segment.parquet',
    size_bytes: 1_024,
    record_count: 360,
    updated_at: '2023-01-04T01:00:00Z'
  }
];

directoryResponseItems = mockDirectoryItems;

const createJsonResponse = (payload: unknown) => ({
  ok: true,
  status: 200,
  json: async () => payload,
  text: async () => JSON.stringify(payload)
});

const clone = <T,>(value: T): T => JSON.parse(JSON.stringify(value)) as T;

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
    if (url.includes('refresh=true')) {
      symbolRangeResponse = clone(refreshedSymbolRangeResponse);
      return createJsonResponse(clone(symbolRangeResponse));
    }
    return createJsonResponse(clone(symbolRangeResponse));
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

const extractRecordCounts = (rows: NodeListOf<Element>): number[] => {
  return Array.from(rows).map((row) => {
    const cells = row.querySelectorAll('td');
    const cell = cells.item(4);
    if (!cell) {
      throw new Error('Record count cell missing');
    }
    const text = cell.textContent?.trim() ?? '';
    if (!text || text === '—') {
      throw new Error('Record count should render numeric value');
    }
    const numeric = Number(text.replace(/[^\d]/g, ''));
    if (!Number.isFinite(numeric)) {
      throw new Error(`Record count should be numeric, received ${text}`);
    }
    return numeric;
  });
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
  symbolRangeResponse = clone(initialSymbolRangeResponse);
  progressHandlers = {};
  subscriptionDisposed = false;
  const renderResult = render(
    <Provider store={store}>
      <MarketDataModal open onClose={() => undefined} />
    </Provider>
  );
  const user = userEvent.setup({ document: window.document });
  let initialLastRefreshedText = '';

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

  await waitFor(() => {
    const rows = document.querySelectorAll('[data-testid="catalog-entry-row"]');
    if (rows.length !== 2) {
      throw new Error('Catalog should render initial entries');
    }
    const sortedCounts = extractRecordCounts(rows).sort((a, b) => a - b);
    if (sortedCounts[0] !== 300 || sortedCounts[1] !== 600) {
      throw new Error('Initial record counts should match payload values');
    }
    const refreshValue = document.querySelector('.refreshValue') as HTMLElement | null;
    if (!refreshValue || !refreshValue.textContent || refreshValue.textContent.trim() === '—') {
      throw new Error('Catalog refresh timestamp should be visible');
    }
    initialLastRefreshedText = refreshValue.textContent.trim();
  });

  const initialCatalog = document.querySelector('[data-testid="market-data-catalog"]');
  if (!initialCatalog?.textContent?.includes('/cache/dom/ES/20230101T010000Z-20230101T013000Z.parquet')) {
    throw new Error('Initial catalog entries should include DOM cache path');
  }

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
    const rows = document.querySelectorAll('[data-testid="catalog-entry-row"]');
    if (rows.length !== 2) {
      throw new Error('Catalog should keep two entries after refresh');
    }
    const sortedCounts = extractRecordCounts(rows).sort((a, b) => a - b);
    if (sortedCounts[0] !== 600 || sortedCounts[1] !== 1_200) {
      throw new Error('Refreshed record counts should update to new values');
    }
  });

  await waitFor(() => {
    const updatedCatalog = document.querySelector('[data-testid="market-data-catalog"]');
    if (!updatedCatalog?.textContent?.includes('/cache/dom/ES/20230101T020000Z-20230101T023000Z.parquet')) {
      throw new Error('Catalog entries should update after refresh response');
    }
  });

  await waitFor(() => {
    const refreshValue = document.querySelector('.refreshValue');
    if (!refreshValue || !refreshValue.textContent || refreshValue.textContent.trim() === initialLastRefreshedText) {
      throw new Error('Catalog refresh timestamp should update after refresh');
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
  symbolRangeResponse = clone(initialSymbolRangeResponse);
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
  symbolRangeResponse = clone(initialSymbolRangeResponse);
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
