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

import type { AnyAction } from '@reduxjs/toolkit';
import type { AppDispatch } from '@store/index';
import { normalizePriceByTick } from '@features/dashboard/utils/priceFormatting';
import {
  normalizeBarEventPayload,
  normalizeDepthPayload,
  normalizeTickerPayload
} from './marketNormalization.js';
import { MarketRealtimeClient } from './marketRealtime.js';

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

const normalizedDoublePrice = normalizePriceByTick(49848, 'MNQ', { reference: 24574 });
if (normalizedDoublePrice === null) {
  throw new Error('normalizePriceByTick should return a numeric value when reference is available');
}
assert(
  Math.abs(normalizedDoublePrice - 24924) < 1e-6,
  'normalizePriceByTick should downscale doubled futures prices when reference implies half the value'
);

const normalizedStablePrice = normalizePriceByTick(24924, 'MNQ', { reference: 24574 });
if (normalizedStablePrice === null) {
  throw new Error('normalizePriceByTick should preserve finite prices');
}
assert(
  Math.abs(normalizedStablePrice - 24924) < 1e-6,
  'normalizePriceByTick should leave already-normalized prices untouched'
);

const rootSymbolDepth = normalizeDepthPayload(
  {
    symbol: 'MNQ',
    best_bid_price: '17500.25',
    best_bid_size: '3',
    best_ask_price: 17500.75,
    best_ask_size: 4,
    total_bid_size: '18',
    total_ask_size: '21',
    timestamp: '2024-05-01T12:15:00Z'
  },
  'MNQM4'
);

if (!rootSymbolDepth) {
  throw new Error('normalizeDepthPayload should accept snapshots when root symbols match');
}
assert(rootSymbolDepth.symbol === 'MNQ', 'normalizeDepthPayload should preserve payload symbol');
assert(rootSymbolDepth.bids.length === 1, 'normalizeDepthPayload should include synthesized best bid level');
assert(rootSymbolDepth.asks.length === 1, 'normalizeDepthPayload should include synthesized best ask level');
const totalBidSize = rootSymbolDepth.totalBidSize ?? null;
const totalAskSize = rootSymbolDepth.totalAskSize ?? null;
assert(
  totalBidSize === 18 && totalAskSize === 21,
  'normalizeDepthPayload should propagate total sizes when provided'
);
const midPrice = rootSymbolDepth.midPrice ?? null;
assert(
  midPrice !== null && Math.abs(midPrice - 17500.5) < 1e-6,
  'normalizeDepthPayload should compute mid price from best levels'
);

const mismatchedDepth = normalizeDepthPayload(
  {
    symbol: 'CL',
    best_bid_price: 80.1,
    best_bid_size: 2,
    best_ask_price: 80.2,
    best_ask_size: 3
  },
  'MNQM4'
);

assert(mismatchedDepth === null, 'normalizeDepthPayload should ignore depth when root symbols differ');

(() => {
  const dispatched: AnyAction[] = [];
  const dispatch: AppDispatch = ((action: Parameters<AppDispatch>[0]) => {
    if (typeof action === 'function') {
      throw new Error('Thunk actions are not supported in this test harness');
    }
    dispatched.push(action as AnyAction);
    return action;
  }) as AppDispatch;

  const client = new MarketRealtimeClient({
    dispatch,
    tokenProvider: () => 'token',
    symbolProvider: () => 'MNQM4',
    timeframeProvider: () => '1m',
    symbolMetadataProvider: () => ({ tickSize: 0.25 })
  });

  const ackBar = {
    timestamp: '2024-05-01T12:20:00Z',
    open: 14789.5,
    high: 14795.75,
    low: 14788.25,
    close: 14794,
    volume: 123
  };

  const result = (client as unknown as {
    ingestAckSnapshot: (payload: unknown) => {
      depthApplied: boolean;
      tickerApplied: boolean;
      barApplied: boolean;
      historyApplied: boolean;
    };
  }).ingestAckSnapshot({
    snapshots: {
      symbol: 'MNQM4',
      timeframe: '1m',
      latest_bar: ackBar
    }
  });

  assert(result.historyApplied, 'ingestAckSnapshot should seed historical bars when latest_bar is provided');
  assert(result.barApplied, 'ingestAckSnapshot should forward latest_bar to bar handler');

  const historyAction = dispatched.find((action) => action?.type === 'market/setMarketKlineSnapshot');
  if (!historyAction) {
    throw new Error('ingestAckSnapshot should dispatch setMarketKlineSnapshot');
  }
  const historyPayload = historyAction.payload;
  if (!historyPayload) {
    throw new Error('setMarketKlineSnapshot action should contain payload');
  }
  assert(historyPayload.symbol === 'MNQM4', 'historical snapshot should retain subscription symbol');
  assert(historyPayload.timeframe === '1m', 'historical snapshot should retain timeframe context');
  assert(historyPayload.intervalSeconds === 60, 'historical snapshot should infer 1m interval');
  assert(historyPayload.durationSeconds === 60 * 60, 'historical snapshot should infer 1h duration window');
  assertDeepEqual(historyPayload.bars, [ackBar], 'historical snapshot should contain promoted latest_bar');

  const upsertAction = dispatched.find((action) => action?.type === 'market/upsertMarketBar');
  if (!upsertAction) {
    throw new Error('ingestAckSnapshot should upsert the promoted bar');
  }
  const upsertPayload = upsertAction.payload;
  if (!upsertPayload) {
    throw new Error('upsertMarketBar action should include payload');
  }
  assert(upsertPayload.symbol === 'MNQM4', 'upsertMarketBar should annotate symbol context');
  assert(upsertPayload.timeframe === '1m', 'upsertMarketBar should annotate timeframe context');
  assertDeepEqual(upsertPayload.bar, ackBar, 'upsertMarketBar should forward normalized bar');
})();

console.log('marketRealtime normalization helpers tests passed');
