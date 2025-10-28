const assert = (condition: unknown, message: string): void => {
  if (!condition) {
    throw new Error(message);
  }
};

import reducer, { setPositions, updatePositionPricing } from './accountSlice.js';
import { setTickerSnapshot as setMarketTickerSnapshot } from './marketSlice.js';

const createBaseState = () => reducer(undefined, { type: '@@INIT' });

const shortPosition = {
  id: 'short-1',
  symbol: 'ESM4',
  direction: 'short' as const,
  quantity: 2,
  avgPrice: 100,
  markPrice: 100,
  pnl: 0,
  multiplier: 1
};

const stateWithShort = reducer(createBaseState(), setPositions([shortPosition]));

const updated = reducer(stateWithShort, updatePositionPricing({ symbol: 'ESM4', price: 110 }));
const updatedPosition = updated.positions[0];

assert(updatedPosition.pnl === -20, 'Short positions should lose value when price rises');
assert(updatedPosition.markPrice === 110, 'Short position mark price should update with latest price');

const mnqPosition = {
  id: 'mnq-1',
  symbol: 'MNQZ4',
  direction: 'long' as const,
  quantity: 1,
  avgPrice: 15000,
  markPrice: 15000,
  pnl: 0,
  multiplier: 2
};

const mnqState = reducer(createBaseState(), setPositions([mnqPosition]));
const mnqUpdated = reducer(mnqState, updatePositionPricing({ symbol: 'MNQZ4', price: 15001 }));
const mnqUpdatedPosition = mnqUpdated.positions[0];

assert(mnqUpdatedPosition.pnl === 2, 'MNQ positions should gain $2 per point when price rises by one point');
assert(mnqUpdatedPosition.markPrice === 15001, 'MNQ mark price should update to the latest price');

const rootPosition = {
  id: 'es-root-1',
  symbol: 'ES',
  direction: 'long' as const,
  quantity: 1,
  avgPrice: 4200,
  markPrice: 4200,
  pnl: 0,
  multiplier: 1
};

const rootState = reducer(createBaseState(), setPositions([rootPosition]));
const rootPricingUpdated = reducer(
  rootState,
  updatePositionPricing({ symbol: 'ESM4', price: 4210 })
);
const rootPricingPosition = rootPricingUpdated.positions[0];

assert(rootPricingPosition.markPrice === 4210, 'Root symbol positions should update with month symbol pricing');
assert(rootPricingPosition.pnl === 10, 'Root symbol pricing should compute floating PnL against month symbol updates');

const tickerState = reducer(createBaseState(), setPositions([rootPosition]));
const tickerUpdated = reducer(
  tickerState,
  setMarketTickerSnapshot({
    symbol: 'ESM4',
    last: 4220,
    close: 4200,
    bid: 4219.75,
    ask: 4220.25
  } as Parameters<typeof setMarketTickerSnapshot>[0])
);
const tickerUpdatedPosition = tickerUpdated.positions[0];

assert(
  tickerUpdatedPosition.markPrice === 4220,
  'Ticker snapshots using month symbols should update root symbol positions'
);
assert(
  tickerUpdatedPosition.pnl === 20,
  'Ticker snapshots should compute PnL updates for root symbol positions when month symbol snapshots arrive'
);

console.log('accountSlice floating PnL tests passed');
