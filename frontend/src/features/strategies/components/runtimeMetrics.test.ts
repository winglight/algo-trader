import type { StrategyRuntimeDetail } from '@features/dashboard/types';
import {
  buildDomRuntimeMetrics,
  formatDataFeedHint,
  formatReceivingStatus,
  formatRuntimeSeconds,
  formatStopPrice
} from './runtimeMetrics';

const assert = (condition: unknown, message: string): void => {
  if (!condition) {
    throw new Error(message);
  }
};

const assertEqual = (left: unknown, right: unknown, message: string): void => {
  if (left !== right) {
    throw new Error(`${message}\nExpected: ${right}\nReceived: ${left}`);
  }
};

const runtimeLogs = Array.from({ length: 22 }, (_, index) => ({
  level: index % 2 === 0 ? 'error' : 'info',
  message: `event-${index}`,
  timestamp: 1_700_000_000 + index * 5,
  details: index === 5 ? { code: 'RETRY', attempts: 3 } : undefined
}));

const runtimeDetail: StrategyRuntimeDetail = {
  strategyId: 'demo/dom',
  status: { active: true, enabled: true },
  snapshot: {
    summary: {
      is_receiving_data: 'true',
      runtime_seconds: '15',
      processed_count: '50',
      threshold_hits: 3,
      buy_signals: 2,
      sell_signals: 1,
      sl_enabled: 'true',
      sl_price: '101.23',
      tp_enabled: 'false',
      tp_price: null,
      data_push_reason: 'warming up'
    },
    data_push: {
      awaiting_data: 'true',
      active: true,
      enabled: true,
      subscription: 'depth@binance',
      symbol: 'BTCUSDT',
      last_data_timestamp: 1_700_000_123,
      status_reason: 'booting',
      logs: runtimeLogs
    },
    runtime_seconds: 17,
    processed_count: 55,
    threshold_hits: 4,
    buy_signals: 3,
    sell_signals: 2,
    sl_enabled: true,
    sl_price: 102.25,
    tp_enabled: true,
    tp_price: 112.75
  }
};

const domMetrics = buildDomRuntimeMetrics(runtimeDetail);

assertEqual(domMetrics.isReceivingData, true, 'Receiving state should prefer summary boolean strings');
assertEqual(domMetrics.receivingReason, 'booting', 'Receiving reason should resolve from data push state');
assertEqual(domMetrics.awaitingData, false, 'Awaiting should disable when data is already being received');
assertEqual(domMetrics.dataPushActive, true, 'Data push active flag should read from nested state');
assertEqual(domMetrics.dataPushEnabled, true, 'Data push enabled flag should default from active state');
assertEqual(domMetrics.dataPushSubscription, 'depth@binance', 'Subscription should read from nested state');
assertEqual(domMetrics.dataPushSymbol, 'BTCUSDT', 'Symbol should read from nested state');
assert(domMetrics.dataPushLastTimestamp !== null, 'Last timestamp should parse into human readable form');
assertEqual(domMetrics.runtimeSeconds, 15, 'Runtime seconds should parse numeric strings');
assertEqual(domMetrics.processedCount, 50, 'Processed count should parse numeric strings');
assertEqual(domMetrics.thresholdHits, 3, 'Threshold hits should come from summary when available');
assertEqual(domMetrics.buySignals, 2, 'Buy signals should use summary-provided counts');
assertEqual(domMetrics.sellSignals, 1, 'Sell signals should use summary-provided counts');
assertEqual(domMetrics.stopLossEnabled, true, 'Stop loss enabled should resolve from summary string values');
assertEqual(domMetrics.stopLossPrice, 101.23, 'Stop loss price should parse decimal strings');
assertEqual(domMetrics.takeProfitEnabled, false, 'Take profit enabled should parse falsey strings');
assertEqual(domMetrics.takeProfitPrice, null, 'Take profit price should remain null when missing');

assertEqual(domMetrics.dataFeedLogs.length, 20, 'Data feed logs should be capped at the latest 20 entries');
const firstLog = domMetrics.dataFeedLogs[0];
assertEqual(firstLog?.id, 'log-2', 'Trimmed logs should start from the third generated entry');
assertEqual(firstLog?.level, 'ERROR', 'Log level should be uppercased');
assert(
  firstLog?.timestamp?.includes('1970') ?? false,
  'Numeric timestamps should be converted to locale strings'
);

const detailLog = domMetrics.dataFeedLogs.find((entry) => entry.message === 'event-5');
assert(detailLog, 'Specific log entries should be preserved after trimming');
if (detailLog) {
  const attempts = detailLog.details.find((item) => item.key === 'attempts');
  assertEqual(attempts?.value, '3', 'Structured log details should be flattened to key/value pairs');
}

assertEqual(formatReceivingStatus(domMetrics), 'Yes', 'Receiving copy should display "Yes" when active');

const awaitingMetrics = { ...domMetrics, isReceivingData: null, awaitingData: true };
assertEqual(
  formatReceivingStatus(awaitingMetrics),
  'Awaiting DOM data… (booting)',
  'Awaiting status should include the reason when present'
);

const awaitingWithoutReason = { ...domMetrics, isReceivingData: null, awaitingData: true, receivingReason: null };
assertEqual(
  formatReceivingStatus(awaitingWithoutReason),
  'Awaiting DOM data…',
  'Awaiting status should fall back to generic copy when reason is missing'
);

const stoppedMetrics = { ...domMetrics, isReceivingData: false, awaitingData: false, receivingReason: 'manual stop' };
assertEqual(
  formatReceivingStatus(stoppedMetrics),
  'No — manual stop',
  'Stopped status should display the stop reason'
);

const unknownMetrics = { ...domMetrics, isReceivingData: null, awaitingData: false, receivingReason: null };
assertEqual(
  formatReceivingStatus(unknownMetrics),
  '—',
  'Unknown status without a reason should display an em dash'
);

assertEqual(formatRuntimeSeconds(domMetrics.runtimeSeconds), '15', 'Runtime seconds should be formatted as integers');
assertEqual(formatRuntimeSeconds(null), '—', 'Missing runtime seconds should render an em dash');
assertEqual(formatRuntimeSeconds(Number.POSITIVE_INFINITY), 'Infinity', 'Infinite runtime should fall back to raw string form');

assertEqual(formatStopPrice(false, 123.45), '未启用', 'Disabled stop prices should return the not-enabled copy');
assertEqual(formatStopPrice(true, 101.23), '$101.23', 'Enabled stop prices should format as USD currency');
assertEqual(formatStopPrice(true, Number.POSITIVE_INFINITY), 'Infinity', 'Non-finite prices should fall back to string form');

const awaitingDetail = JSON.parse(JSON.stringify(runtimeDetail)) as StrategyRuntimeDetail;
awaitingDetail.snapshot.summary = { ...awaitingDetail.snapshot.summary, is_receiving_data: 'false' };
const awaitingDomMetrics = buildDomRuntimeMetrics(awaitingDetail);
assertEqual(awaitingDomMetrics.awaitingData, true, 'Awaiting should remain true when feed active but no DOM received');

const dataFeedHint = formatDataFeedHint(domMetrics);
assert(dataFeedHint?.includes('推送中'), 'Active feed hint should include 推送中 state');
assert(
  dataFeedHint?.includes('订阅 depth@binance'),
  'Active feed hint should include subscription label'
);
assert(
  dataFeedHint?.includes('标的 BTCUSDT'),
  'Active feed hint should include symbol label'
);
assert(
  dataFeedHint?.includes('最新 20 条'),
  'Active feed hint should reference trimmed log count'
);

const disabledFeedHint = formatDataFeedHint({
  ...domMetrics,
  dataPushActive: false,
  dataPushEnabled: false,
  receivingReason: '手动暂停',
  awaitingData: false,
  dataFeedLogs: []
});
assertEqual(
  disabledFeedHint,
  '未启用 · 原因 手动暂停 · 订阅 depth@binance · 标的 BTCUSDT · 上次DOM ' +
    (domMetrics.dataPushLastTimestamp ?? ''),
  'Disabled feed hint should surface inactive state and reason'
);

console.log('Runtime metrics tests passed');
