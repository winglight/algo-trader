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
  pnl: 0
};

const stateWithShort = reducer(createBaseState(), setPositions([shortPosition]));

const updated = reducer(stateWithShort, updatePositionPricing({ symbol: 'ESM4', price: 110 }));
const updatedPosition = updated.positions[0];

assert(updatedPosition.pnl === -20, 'Short positions should lose value when price rises');
assert(updatedPosition.markPrice === 110, 'Short position mark price should update with latest price');

console.log('accountSlice floating PnL tests passed');
