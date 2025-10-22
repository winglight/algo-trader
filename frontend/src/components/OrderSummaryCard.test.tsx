import React from 'react';
import { renderToString } from 'react-dom/server';
import OrderSummaryCard from './OrderSummaryCard.js';
import type { OrderItem } from '@features/dashboard/types';
import { formatLocalDateTime } from '../utils/dateTime.js';

const assert = (condition: unknown, message: string): void => {
  if (!condition) {
    throw new Error(message);
  }
};

const sampleOrder: OrderItem = {
  id: 'order-1',
  symbol: 'ES',
  side: 'buy',
  type: 'limit',
  quantity: 2,
  filled: 1,
  status: 'working',
  source: 'manual',
  updatedAt: '2024-06-15T12:34:56Z',
  createdAt: '2024-06-15T11:34:56Z',
  executedAt: null,
  account: 'DU123456',
  exchange: 'CME',
  secType: 'FUT',
  commission: 1.5,
  pnl: 12.34,
  realizedPnl: 5.67,
  unrealizedPnl: 6.67,
  strategy: 'strategy-alpha',
  strategyName: 'Alpha Strategy',
  limitPrice: 4200,
  price: 4200,
  fillPrice: null,
  orderSource: 'dashboard'
};

const rendered = renderToString(
  <OrderSummaryCard order={sampleOrder} onSelectSymbol={() => undefined} />
);

const expectedTimestamp = formatLocalDateTime(sampleOrder.updatedAt);

assert(
  rendered.includes(`最新更新 ${expectedTimestamp}`),
  'OrderSummaryCard should render updated timestamp using localized formatter'
);

console.log('OrderSummaryCard component test passed');
