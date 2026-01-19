import React from 'react';
import { Provider } from 'react-redux';
import { configureStore } from '@reduxjs/toolkit';
import { cleanup, fireEvent, render, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { ActiveSubscriptionSummaryPayload } from '@services/marketApi';
import MarketDataModal from './MarketDataModal';
import strategiesReducer, { setMarketDataSubscriptions, setMarketDataSubscriptionsStatus } from '../../store/slices/strategiesSlice';

const { marketBackfillRealtimeDependencies } = await import('../../services/marketBackfillRealtime.js');

const originalDateNow = Date.now;
const fixedTestNow = new Date('2023-01-02T10:20:00Z').getTime();
Date.now = () => fixedTestNow;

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

const baseStrategiesState = strategiesReducer(undefined, { type: '@@INIT' } as never);

const createStore = (
  overrides?: {
    strategies?: Partial<typeof baseStrategiesState>;
    auth?: Record<string, unknown>;
    market?: Record<string, unknown>;
  }
) => {
  const authState = (overrides?.auth ?? { token: 'test-token' }) as Record<string, unknown>;
  const marketState =
    (overrides?.market ?? {
      symbols: [
        {
          symbol: 'ES',
          secType: 'FUT',
          exchange: 'CME',
          currency: 'USD',
          name: 'E-mini S&P'
        }
      ]
    }) as Record<string, unknown>;
  const strategiesState = clone({
    ...baseStrategiesState,
    ...(overrides?.strategies ?? {})
  });
  const authReducer = (state = authState) => state;
  const marketReducer = (state = marketState) => state;
  return configureStore({
    reducer: {
      auth: authReducer,
      market: marketReducer,
      strategies: strategiesReducer
    },
    preloadedState: {
      auth: authState,
      market: marketState,
      strategies: strategiesState
    }
  });
};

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

const clickCoverageTab = async (user: ReturnType<typeof userEvent.setup>) => {
  const coverageTab = (await waitFor(() => {
    const button = Array.from(document.querySelectorAll('button')).find((element) =>
      element.textContent?.includes('覆盖统计')
    );
    if (!button) {
      throw new Error('Coverage tab should exist');
    }
    return button;
  })) as HTMLButtonElement;
  await user.click(coverageTab);
};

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
  const store = createStore();
  const renderResult = render(
    <Provider store={store}>
      <MarketDataModal open onClose={() => undefined} />
    </Provider>
  );
  const user = userEvent.setup({ document: window.document });
  await clickCoverageTab(user);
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
    const barRecord = document.querySelector(
      '[data-testid="market-data-stat-bars-record-count"]'
    ) as HTMLElement | null;
    const domRecord = document.querySelector(
      '[data-testid="market-data-stat-dom-record-count"]'
    ) as HTMLElement | null;
    if (!barRecord || !barRecord.textContent || barRecord.textContent.trim() === '—') {
      throw new Error('Bar record count should render numeric value');
    }
    if (!domRecord || !domRecord.textContent || domRecord.textContent.trim() === '—') {
      throw new Error('DOM record count should render numeric value');
    }
    const parseNumeric = (text: string) => {
      const digits = text.replace(/[^\d]/g, '');
      return digits ? Number(digits) : NaN;
    };
    if (parseNumeric(barRecord.textContent) !== 600) {
      throw new Error('Initial bar record count should match payload value');
    }
    if (parseNumeric(domRecord.textContent) !== 300) {
      throw new Error('Initial DOM record count should match payload value');
    }
  });

  await waitFor(() => {
    const refreshValue = document.querySelector('.refreshValue') as HTMLElement | null;
    if (!refreshValue || !refreshValue.textContent || refreshValue.textContent.trim() === '—') {
      throw new Error('Coverage refresh timestamp should be visible');
    }
    initialLastRefreshedText = refreshValue.textContent.trim();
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
    const barRecord = document.querySelector(
      '[data-testid="market-data-stat-bars-record-count"]'
    ) as HTMLElement | null;
    const domRecord = document.querySelector(
      '[data-testid="market-data-stat-dom-record-count"]'
    ) as HTMLElement | null;
    if (!barRecord || !domRecord) {
      throw new Error('Coverage stats should remain visible after refresh');
    }
    const parseNumeric = (text: string | null | undefined) => {
      if (!text) {
        return NaN;
      }
      const digits = text.replace(/[^\d]/g, '');
      return digits ? Number(digits) : NaN;
    };
    if (parseNumeric(barRecord.textContent) !== 1_200) {
      throw new Error('Bar record count should update to refreshed value');
    }
    if (parseNumeric(domRecord.textContent) !== 600) {
      throw new Error('DOM record count should update to refreshed value');
    }
  });

  await waitFor(() => {
    const refreshValue = document.querySelector('.refreshValue');
    if (!refreshValue || !refreshValue.textContent || refreshValue.textContent.trim() === initialLastRefreshedText) {
      throw new Error('Coverage refresh timestamp should update after refresh');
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

  const store = createStore();
  store.dispatch(setMarketDataSubscriptionsStatus({ status: 'updating' }));

  const renderResult = render(
    <Provider store={store}>
      <MarketDataModal open onClose={() => undefined} />
    </Provider>
  );
  const user = userEvent.setup({ document: window.document });

  const subscriptionsTab = (await waitFor(() => {
    const button = Array.from(document.querySelectorAll('button')).find((element) =>
      element.textContent?.includes('实时订阅')
    );
    if (!button) {
      throw new Error('Subscriptions tab button should exist');
    }
    return button;
  })) as HTMLButtonElement;

  await user.click(subscriptionsTab);

  await waitFor(() => {
    const loading = document.querySelector('[data-testid="market-data-subs-loading"]');
    if (!loading) {
      throw new Error('Loading indicator should render while status is updating');
    }
  });

  store.dispatch(setMarketDataSubscriptionsStatus({ status: 'idle', error: null }));

  await waitFor(() => {
    const empty = document.querySelector('[data-testid="market-data-subs-empty"]');
    if (!empty) {
      throw new Error('Empty state should display when no subscriptions are present');
    }
  });

  store.dispatch(setMarketDataSubscriptionsStatus({ status: 'idle', error: '同步失败' }));

  await waitFor(() => {
    const errorBanner = document.querySelector('[data-testid="market-data-subs-error"]');
    if (!errorBanner || !errorBanner.textContent?.includes('同步失败')) {
      throw new Error('Error banner should surface subscription errors from the store');
    }
  });

  const sampleSubscriptions: ActiveSubscriptionSummaryPayload[] = [
    {
      subscriptionId: 'sub-dom',
      symbol: 'ES',
      secType: 'FUT',
      metadata: { source: 'order_book' },
      streams: [
        {
          subscriptionId: 'sub-dom',
          streamType: 'dom',
          enabled: true,
          ownerCount: 1,
          totalReferences: 2,
          metadata: { channel: 'depth' },
          requestId: 'req-dom-1',
          subscribers: [
            {
              ownerId: 'ws:client-1',
              referenceCount: 2,
              metadata: { origin: 'alpha' },
              name: 'Strategy Alpha',
              subscribedAt: '2023-01-02T08:00:00Z',
              pushedAt: '2023-01-02T10:19:40Z'
            }
          ]
        }
      ],
      ownerCount: 1,
      owners: ['ws:client-1']
    },
    {
      subscriptionId: 'sub-bars',
      symbol: 'ES',
      secType: 'FUT',
      streams: [
        {
          subscriptionId: 'sub-bars',
          streamType: 'bars',
          enabled: true,
          ownerCount: 0,
          totalReferences: null,
          requestId: 'req-bars-1',
          subscribers: []
        }
      ],
      ownerCount: 0,
      owners: []
    },
    {
      subscriptionId: 'sub-ticker',
      symbol: 'AAPL',
      secType: 'STK',
      streams: [
        {
          subscriptionId: 'sub-ticker',
          streamType: 'ticker',
          enabled: true,
          ownerCount: 2,
          totalReferences: 2,
          subscribers: [
            {
              ownerId: 'ws:client-2',
              referenceCount: 1,
              name: 'Strategy Beta',
              subscribedAt: '1672646400000',
              pushedAt: '2023-01-02T09:40:00Z'
            },
            { ownerId: 'ws:client-3', referenceCount: 1 }
          ]
        }
      ],
      ownerCount: 2,
      owners: ['ws:client-2', 'ws:client-3']
    }
  ];

  store.dispatch(
    setMarketDataSubscriptions({
      items: sampleSubscriptions,
      updatedAt: '2023-01-02T08:00:00Z',
      telemetry: { source: 'ws-feed', sequence: 42 },
      error: null
    })
  );
  store.dispatch(setMarketDataSubscriptionsStatus({ status: 'idle', error: null }));

  await waitFor(() => {
    const errorBanner = document.querySelector('[data-testid="market-data-subs-error"]');
    if (errorBanner) {
      throw new Error('Error banner should disappear once the error is cleared');
    }
    const summary = document.querySelector('[data-testid="market-data-subs-summary"]');
    if (!summary || !summary.textContent?.includes('DOM 1') || !summary.textContent.includes('Bars 1')) {
      throw new Error('Summary text should reflect subscription counts');
    }
    const source = document.querySelector('[data-testid="market-data-subs-source"]');
    if (!source || !source.textContent?.includes('ws-feed')) {
      throw new Error('Telemetry source should display the feed origin');
    }
    const statusText = document.querySelector('[data-testid="market-data-subs-status"]');
    if (!statusText || !statusText.textContent?.includes('已同步')) {
      throw new Error('Status indicator should show idle state after synchronization');
    }
  });

  await waitFor(() => {
    const rows = document.querySelectorAll('[data-testid="market-data-subs-row"]');
    if (rows.length !== 4) {
      throw new Error('Expected subscription rows for each stream subscriber');
    }
    
    // Find the row containing Strategy Alpha (should be the ES/dom row)
    const strategyAlphaRow = Array.from(rows).find(row => 
      row.textContent?.includes('Strategy Alpha')
    );
    if (!strategyAlphaRow) {
      throw new Error('Subscriber display should include the provided name "Strategy Alpha"');
    }
    if (!strategyAlphaRow.textContent?.includes('req-dom-1')) {
      throw new Error('Stream request identifier should be visible in the listing');
    }
    if (!strategyAlphaRow.textContent?.includes('小时')) {
      throw new Error('Subscriber subscription time should be displayed as a relative duration');
    }
    if (!strategyAlphaRow.textContent?.includes('秒前')) {
      throw new Error('Latest push timestamp should render as a relative duration');
    }

    const strategyBetaRow = Array.from(rows).find(row => row.textContent?.includes('Strategy Beta'));
    if (!strategyBetaRow) {
      throw new Error('Ticker subscriber row should be rendered for Strategy Beta');
    }
    if (!strategyBetaRow.textContent?.includes('10 小时前')) {
      throw new Error('Ticker subscriber subscribedAt timestamp should render as relative hours');
    }
    if (!strategyBetaRow.textContent?.includes('40 分钟前')) {
      throw new Error('Ticker subscriber pushedAt timestamp should render as relative minutes');
    }

    const empty = document.querySelector('[data-testid="market-data-subs-empty"]');
    if (empty) {
      throw new Error('Empty state should be hidden once subscriptions are available');
    }
    const stopButton = Array.from(document.querySelectorAll('button')).find((element) =>
      element.textContent === '取消订阅'
    );
    if (!stopButton) {
      throw new Error('Stop button should be available for active subscriptions');
    }
  });

  renderResult.unmount();
  await cleanup();
})();

console.log('MarketDataModal subscriptions state test passed');

await (async () => {
  const store = createStore();
  const renderResult = render(
    <Provider store={store}>
      <MarketDataModal open onClose={() => undefined} />
    </Provider>
  );
  const user = userEvent.setup({ document: window.document });

  const subscriptionsTab = (await waitFor(() => {
    const button = Array.from(document.querySelectorAll('button')).find((element) =>
      element.textContent?.includes('实时订阅')
    );
    if (!button) {
      throw new Error('Subscriptions tab button should exist for dedup test');
    }
    return button;
  })) as HTMLButtonElement;

  await user.click(subscriptionsTab);

  const sharedOwnerSubscriptions: ActiveSubscriptionSummaryPayload[] = [
    {
      subscriptionId: 'shared-owner-sub',
      symbol: 'ES',
      secType: 'FUT',
      streams: [
        {
          subscriptionId: 'shared-owner-sub',
          streamType: 'dom',
          enabled: true,
          ownerCount: 1,
          totalReferences: 2,
          requestId: 'req-shared',
          subscribers: [
            {
              ownerId: 'ws:owner-duplicate',
              referenceCount: 1,
              source: 'strategy-service',
              name: 'Dom1',
              subscribedAt: '2023-01-02T10:00:00Z',
              pushedAt: '2023-01-02T10:18:00Z'
            },
            {
              ownerId: 'ws:owner-duplicate',
              referenceCount: 1,
              source: 'momentum-service',
              name: 'Momentum5',
              subscribedAt: '2023-01-02T10:05:00Z',
              pushedAt: '2023-01-02T10:17:00Z'
            }
          ]
        }
      ],
      ownerCount: 1,
      owners: ['ws:owner-duplicate']
    }
  ];

  store.dispatch(
    setMarketDataSubscriptions({
      items: sharedOwnerSubscriptions,
      updatedAt: '2023-01-02T10:10:00Z',
      telemetry: { source: 'ws-feed' },
      error: null
    })
  );
  store.dispatch(setMarketDataSubscriptionsStatus({ status: 'idle', error: null }));

  await waitFor(() => {
    const rows = Array.from(document.querySelectorAll('[data-testid="market-data-subs-row"]'));
    if (rows.length !== 2) {
      throw new Error('Subscribers with different sources should render two distinct rows');
    }
    const rowTexts = rows.map((row) => row.textContent ?? '');
    if (!rowTexts.some((text) => text.includes('strategy-service') && text.includes('Dom1'))) {
      throw new Error('First subscriber row should display the strategy-service source and Dom1 label');
    }
    if (!rowTexts.some((text) => text.includes('momentum-service') && text.includes('Momentum5'))) {
      throw new Error('Second subscriber row should display the momentum-service source and Momentum5 label');
    }
  });

  renderResult.unmount();
  await cleanup();
})();

console.log('MarketDataModal shared owner subscriber test passed');

await (async () => {
  const store = createStore();
  const renderResult = render(
    <Provider store={store}>
      <MarketDataModal open onClose={() => undefined} />
    </Provider>
  );
  const user = userEvent.setup({ document: window.document });

  const subscriptionsTab = await waitFor(() => {
    const button = Array.from(document.querySelectorAll('button')).find((element) =>
      element.textContent?.includes('实时订阅')
    );
    if (!button) {
      throw new Error('Subscriptions tab button should be available');
    }
    return button as HTMLButtonElement;
  });
  await user.click(subscriptionsTab);

  const toggle = await waitFor(() => {
    const element = document.querySelector('[data-testid="market-data-streaming-toggle"]');
    if (!element) {
      throw new Error('Streaming toggle button should render inside the subscriptions tab');
    }
    return element as HTMLButtonElement;
  });
  if (!toggle.textContent?.includes('Streaming 模式')) {
    throw new Error('Streaming toggle should default to the streaming label');
  }

  await user.click(toggle);

  await waitFor(() => {
    if (!toggle.textContent?.includes('手动模式')) {
      throw new Error('Streaming toggle should reflect manual mode after clicking');
    }
  });

  await waitFor(() => {
    const manualBanner = document.querySelector('[data-testid="market-data-subs-manual-banner"]');
    if (!manualBanner) {
      throw new Error('Manual mode banner should appear when streaming is disabled');
    }
  });

  renderResult.unmount();
  await cleanup();
})();

console.log('MarketDataModal streaming toggle test passed');

await (async () => {
  fetchCalls.length = 0;
  directoryResponseItems = mockDirectoryItems;
  directoryPreferredSymbol = null;
  shouldFailRefreshRequest = false;
  symbolRangeResponse = clone(initialSymbolRangeResponse);
  progressHandlers = {};
  subscriptionDisposed = false;
  const store = createStore();
  const renderResult = render(
    <Provider store={store}>
      <MarketDataModal open onClose={() => undefined} />
    </Provider>
  );

  const verboseStatus =
    'Stream update: the upstream provider reported a transient spike in load that should recover shortly after automated retries are processed.';
  const normalizedVerboseStatus = verboseStatus.replace(/\s+/g, ' ').trim();
  store.dispatch(
    setMarketDataSubscriptions({
      items: [],
      updatedAt: '2023-01-02T09:00:00Z',
      telemetry: { status: verboseStatus },
      error: null
    })
  );
  store.dispatch(setMarketDataSubscriptionsStatus({ status: 'idle', error: null }));

  // Switch to subscriptions tab to see telemetry
  const user = userEvent.setup({ document: window.document });
  const subscriptionsTab = Array.from(document.querySelectorAll('button')).find((element) =>
    element.textContent === '实时订阅'
  );
  if (subscriptionsTab) {
    await user.click(subscriptionsTab);
  }

  await waitFor(() => {
    const source = document.querySelector('[data-testid="market-data-subs-source"]');
    if (!source || !source.textContent) {
      throw new Error('Telemetry label should render a fallback summary');
    }
    const content = source.textContent.trim();
    if (!content) {
      throw new Error('Telemetry label should not be empty when summary is available');
    }
    if (content.includes('{') || content.includes('}')) {
      throw new Error('Telemetry label should not render a JSON blob');
    }
    if (!content.endsWith('…')) {
      throw new Error('Telemetry label should truncate lengthy summaries with an ellipsis');
    }
    if (content.length > 80) {
      throw new Error('Telemetry label should be trimmed to a reasonable length');
    }
    const expectedPrefix = normalizedVerboseStatus.slice(0, 10);
    if (!content.startsWith(expectedPrefix)) {
      throw new Error('Telemetry label should begin with the normalized status message');
    }
  });

  renderResult.unmount();
  await cleanup();
})();

console.log('MarketDataModal telemetry summary fallback test passed');

await (async () => {
  fetchCalls.length = 0;
  directoryResponseItems = mockDirectoryItems;
  directoryPreferredSymbol = null;
  shouldFailRefreshRequest = false;
  symbolRangeResponse = clone(initialSymbolRangeResponse);
  progressHandlers = {};
  subscriptionDisposed = false;
  const store = createStore();
  const renderResult = render(
    <Provider store={store}>
      <MarketDataModal open onClose={() => undefined} />
    </Provider>
  );
  const user = userEvent.setup({ document: window.document });
  await clickCoverageTab(user);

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

  const store = createStore();
  const renderResult = render(
    <Provider store={store}>
      <MarketDataModal open onClose={() => undefined} />
    </Provider>
  );
  const user = userEvent.setup({ document: window.document });
  await clickCoverageTab(user);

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

Date.now = originalDateNow;
marketBackfillRealtimeDependencies.subscribeWebSocket = originalSubscribeWebSocket;

// Resubscribe action and Bars display test
await (async () => {
  fetchCalls.length = 0;
  const store = createStore();
  const renderResult = render(
    <Provider store={store}>
      <MarketDataModal open onClose={() => undefined} />
    </Provider>
  );
  const user = userEvent.setup({ document: window.document });
  const subscriptionsTab = (await waitFor(() => {
    const button = Array.from(document.querySelectorAll('button')).find((element) =>
      element.textContent?.includes('实时订阅')
    );
    if (!button) {
      throw new Error('Subscriptions tab button should exist');
    }
    return button;
  })) as HTMLButtonElement;
  await user.click(subscriptionsTab);

  const sampleSubscriptions: ActiveSubscriptionSummaryPayload[] = [
    {
      subscriptionId: 'sub-bars-2',
      symbol: 'ES',
      secType: 'FUT',
      streams: [
        {
          subscriptionId: 'sub-bars-2',
          streamType: 'bars',
          enabled: true,
          ownerCount: 1,
          totalReferences: 1,
          requestId: 'req-bars-2',
          subscribers: [
            {
              ownerId: 'strategy-service',
              referenceCount: 1,
              source: 'Momentum5',
              name: 'Momentum5',
              subscribedAt: '2023-01-02T08:00:00Z',
              pushedAt: '2023-01-02T10:19:40Z'
            }
          ]
        }
      ],
      ownerCount: 1,
      owners: ['strategy-service']
    }
  ];
  store.dispatch(
    setMarketDataSubscriptions({
      items: sampleSubscriptions,
      updatedAt: '2023-01-02T08:00:00Z',
      telemetry: { source: 'ws-feed' },
      error: null
    })
  );
  store.dispatch(setMarketDataSubscriptionsStatus({ status: 'idle', error: null }));

  await waitFor(() => {
    const rows = document.querySelectorAll('[data-testid="market-data-subs-row"]');
    if (rows.length !== 1) {
      throw new Error('Bars subscriber row should render');
    }
    const text = rows[0]?.textContent ?? '';
    if (!text.includes('Momentum5')) {
      throw new Error('Bars subscriber should display Momentum5 as name/source');
    }
  });

  (globalThis as unknown as Record<string, unknown>).fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : '';
    fetchCalls.push({ url, init });
    if (url.includes('/market/subscription/resubscribe')) {
      return createJsonResponse({ active: 1, restarted: 1, status: 'complete' });
    }
    return createJsonResponse({});
  };

  const resubscribeButton = (await waitFor(() => {
    const btn = Array.from(document.querySelectorAll('button')).find((el) => el.textContent === '重新订阅');
    if (!btn) {
      throw new Error('Resubscribe button should be available');
    }
    return btn;
  })) as HTMLButtonElement;
  await user.click(resubscribeButton);

  await waitFor(() => {
    const call = fetchCalls.find((c) => c.url.includes('/market/subscription/resubscribe'));
    if (!call) {
      throw new Error('Resubscribe request should be issued');
    }
    if ((call.init?.method ?? 'GET').toUpperCase() !== 'POST') {
      throw new Error('Resubscribe request should use POST method');
    }
  });

  renderResult.unmount();
  await cleanup();
})();

console.log('MarketDataModal resubscribe and Bars display test passed');
