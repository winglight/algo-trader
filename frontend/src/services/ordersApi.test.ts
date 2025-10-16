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

import { mapOrderEventToChanges, mapOrderRecord } from './ordersApi.js';

const record = {
  id: 42,
  symbol: 'ESM4',
  side: 'Long',
  order_type: 'STOP LIMIT',
  quantity: '10',
  filled_quantity: '5',
  status: 'cancelled - partial',
  price: '4221.75',
  timestamp: '2024-04-01T12:00:00Z',
  metadata: { source: 'strategy-alpha' }
};

const normalized = mapOrderRecord(record);

assertDeepEqual(
  normalized,
  {
    id: '42',
    symbol: 'ESM4',
    side: 'buy',
    type: 'stop',
    quantity: 10,
    filled: 5,
    price: 4221.75,
    status: 'cancelled',
    source: 'strategy-alpha',
    updatedAt: '2024-04-01T12:00:00Z',
    ruleId: null
  },
  'mapOrderRecord should normalize quantities, status, and metadata'
);

const event = {
  order_id: 'A1',
  side: 'S',
  filled_quantity: '3',
  status: 'executed',
  order_type: 'market',
  timestamp: '2024-04-02T08:00:00Z',
  metadata: { source: 'desk' }
};

const eventResult = mapOrderEventToChanges(event);

assertDeepEqual(
  eventResult,
  {
    id: 'A1',
    changes: {
      side: 'sell',
      filled: 3,
      status: 'filled',
      type: 'market',
      source: 'desk',
      updatedAt: '2024-04-02T08:00:00Z'
    }
  },
  'mapOrderEventToChanges should derive change set from payload'
);

const missingIdentifier = mapOrderEventToChanges({ status: 'pending' });
assert(missingIdentifier === null, 'mapOrderEventToChanges should return null when identifier missing');

console.log('ordersApi mapping helpers tests passed');
