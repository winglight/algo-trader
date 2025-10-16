const assert = (condition: unknown, message: string): void => {
  if (!condition) {
    throw new Error(message);
  }
};

import { mapAccountSummary } from './accountApi.js';

type SummaryPayload = Parameters<typeof mapAccountSummary>[0];

const payload: SummaryPayload = {
  account: 'DU123456',
  currency: 'USD',
  updated_at: '2024-05-01T10:00:00Z',
  metrics: {
    NetLiquidation: 100_000,
    AvailableFunds: 62_500,
    TotalCashValue: 81_200,
    InitialMarginRequirement: 37_500
  },
  fields: {
    RealizedPnL: { value: '12,345.67', currency: 'USD' },
    UnrealizedPnL: { value: '(1,234.56)', currency: 'USD' },
    DailyPnL: { value: '845.12', currency: 'USD' }
  }
};

const summary = mapAccountSummary(payload);

assert(summary.pnlRealized === 12345.67, 'Realized PnL should parse numeric strings from fields');
assert(summary.pnlUnrealized === -1234.56, 'Unrealized PnL should parse negative values wrapped in parentheses');
assert(summary.pnlRealizedToday === 845.12, 'Realized today should parse optional field values when metrics are absent');

console.log('accountApi summary mapping tests passed');
