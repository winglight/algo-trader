const assert = (condition: unknown, message: string): void => {
  if (!condition) {
    throw new Error(message);
  }
};

import reducer, { upsertOrder, updateOrder } from './ordersSlice.js';

const createBaseState = () => reducer(undefined, { type: '@@INIT' });

const baseOrder = {
  id: 'order-1',
  symbol: 'ESM4',
  side: 'buy' as const,
  type: 'market' as const,
  quantity: 2,
  filled: 2,
  status: 'filled' as const,
  source: 'broker',
  updatedAt: '2024-01-01T00:00:00.000Z',
  commission: 1.5,
  pnl: 320,
  realizedPnl: 300
};

const stateWithFilledOrder = reducer(createBaseState(), upsertOrder(baseOrder));

const statusOnlyUpdate = {
  id: 'order-1',
  symbol: 'ESM4',
  side: 'buy' as const,
  type: 'market' as const,
  quantity: 2,
  filled: 2,
  status: 'cancelled' as const,
  source: 'broker',
  updatedAt: '2024-01-01T00:05:00.000Z',
  commission: null,
  pnl: null,
  realizedPnl: null
};

const afterStatusOnlyUpsert = reducer(stateWithFilledOrder, upsertOrder(statusOnlyUpdate));

const orderAfterUpsert = afterStatusOnlyUpsert.items[0];

assert(orderAfterUpsert.status === 'cancelled', 'Order status should update from subsequent payloads');
assert(orderAfterUpsert.commission === 1.5, 'Commission should persist when subsequent payload omits metrics');
assert(orderAfterUpsert.pnl === 320, 'PnL should persist when subsequent payload omits metrics');
assert(orderAfterUpsert.realizedPnl === 300, 'Realized PnL should persist when subsequent payload omits metrics');

const afterStatusUpdateAction = reducer(
  afterStatusOnlyUpsert,
  updateOrder({
    id: 'order-1',
    changes: {
      status: 'filled',
      commission: null,
      pnl: null,
      realizedPnl: null
    }
  })
);

const orderAfterUpdate = afterStatusUpdateAction.items[0];

assert(orderAfterUpdate.status === 'filled', 'Order status should update through the updateOrder reducer');
assert(orderAfterUpdate.commission === 1.5, 'Commission should persist when updateOrder receives null metrics');
assert(orderAfterUpdate.pnl === 320, 'PnL should persist when updateOrder receives null metrics');
assert(orderAfterUpdate.realizedPnl === 300, 'Realized PnL should persist when updateOrder receives null metrics');

console.log('ordersSlice metrics persistence tests passed');
