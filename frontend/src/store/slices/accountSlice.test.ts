const assert = (condition: unknown, message: string): void => {
  if (!condition) {
    throw new Error(message);
  }
};

import reducer, { setPositions, updatePositionPricing } from './accountSlice.js';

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

console.log('accountSlice floating PnL tests passed');
