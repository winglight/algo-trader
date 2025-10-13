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

import {
  normalizeBarEventPayload,
  normalizeDepthPayload,
  normalizeTickerPayload
} from './marketNormalization.js';

type NormalizeBarEventContext = Parameters<typeof normalizeBarEventPayload>[1];

const depthSnapshot = normalizeDepthPayload(
  {
    symbol: 'ES',
    bids: [
      { price: 4250.25, size: 3 },
      { price: 4250.0, size: 2 },
      { price: 4249.75, size: 1 }
    ],
    asks: [
      { price: 4250.5, size: 4 },
      { price: 4250.75, size: 5 }
    ],
    mid_price: 4250.375,
    spread: 0.25,
    timestamp: '2024-05-01T12:00:00Z'
  },
  'ES'
);

assertDeepEqual(
  depthSnapshot,
  {
    bids: [
      { price: 4250.25, size: 3 },
      { price: 4250.0, size: 2 },
      { price: 4249.75, size: 1 }
    ],
    asks: [
      { price: 4250.5, size: 4 },
      { price: 4250.75, size: 5 }
    ],
    midPrice: 4250.375,
    spread: 0.25,
    symbol: 'ES',
    updatedAt: '2024-05-01T12:00:00Z'
  },
  'normalizeDepthPayload should map DOM levels into DepthSnapshot'
);

const tickerSnapshot = normalizeTickerPayload(
  {
    symbol: 'NQ',
    bid: 17500.25,
    ask: 17500.75,
    last: 17500.5,
    close: 17480.5,
    last_size: 2,
    timestamp: '2024-05-01T12:01:00Z'
  },
  'NQ'
);

assertDeepEqual(
  tickerSnapshot,
  {
    symbol: 'NQ',
    bid: 17500.25,
    ask: 17500.75,
    last: 17500.5,
    lastSize: 2,
    close: 17480.5,
    midPrice: null,
    spread: 0.5,
    change: 20,
    changePercent: (20 / 17480.5) * 100,
    updatedAt: '2024-05-01T12:01:00Z'
  },
  'normalizeTickerPayload should derive price deltas from payload'
);

const baseContext: NormalizeBarEventContext = {
  symbol: 'ES',
  timeframe: '5m',
  intervalSeconds: 300,
  durationSeconds: 3600
};

const snapshotResult = normalizeBarEventPayload(
  {
    symbol: 'ES',
    timeframe: '5m',
    is_snapshot: true,
    bars: [
      {
        timestamp: '2024-05-01T12:00:00Z',
        open: 4250,
        high: 4251,
        low: 4249.5,
        close: 4250.5,
        volume: 10
      },
      {
        timestamp: '2024-05-01T12:05:00Z',
        open: 4250.5,
        high: 4252,
        low: 4249.75,
        close: 4251.25,
        volume: 8
      }
    ]
  },
  baseContext
);

assert(snapshotResult && snapshotResult.snapshot, 'normalizeBarEventPayload should return snapshot');
assertDeepEqual(
  snapshotResult?.snapshot,
  {
    symbol: 'ES',
    timeframe: '5m',
    intervalSeconds: 300,
    durationSeconds: 3600,
    bars: [
      {
        timestamp: '2024-05-01T12:00:00Z',
        open: 4250,
        high: 4251,
        low: 4249.5,
        close: 4250.5,
        volume: 10
      },
      {
        timestamp: '2024-05-01T12:05:00Z',
        open: 4250.5,
        high: 4252,
        low: 4249.75,
        close: 4251.25,
        volume: 8
      }
    ],
    end: '2024-05-01T12:05:00Z'
  },
  'normalizeBarEventPayload should preserve bar snapshots'
);

const updateResult = normalizeBarEventPayload(
  {
    bar: {
      timestamp: '2024-05-01T12:10:00Z',
      open: 4251.25,
      high: 4252.5,
      low: 4250.75,
      close: 4252,
      volume: 7
    }
  },
  baseContext
);

assert(updateResult && updateResult.bar, 'normalizeBarEventPayload should extract incremental bar updates');
assertDeepEqual(
  updateResult,
  {
    bar: {
      timestamp: '2024-05-01T12:10:00Z',
      open: 4251.25,
      high: 4252.5,
      low: 4250.75,
      close: 4252,
      volume: 7
    },
    symbol: 'ES',
    timeframe: '5m',
    intervalSeconds: 300,
    durationSeconds: 3600
  },
  'normalizeBarEventPayload should include context metadata for incremental updates'
);

console.log('marketRealtime normalization helpers tests passed');
