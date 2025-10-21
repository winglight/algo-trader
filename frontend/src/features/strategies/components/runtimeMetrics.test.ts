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
  id: `log-${index}`,
  level: index % 2 === 0 ? 'ERROR' : 'INFO',
  tone: index % 4 === 0 ? 'neutral' : undefined,
  message: `event-${index}`,
  timestamp: '2024-05-01T00:00:00Z',
  details: index === 5 ? { code: 'RETRY', attempts: 3 } : undefined
}));

const runtimeDetail: StrategyRuntimeDetail = {
  strategyId: 'demo/dom',
  status: { active: true, enabled: true },
  snapshot: {
    summary: {
      is_receiving_data: true,
      awaiting_data: false,
      runtime_seconds: 15,
      processed_count: 50,
      threshold_hits: 3,
      buy_signals: 2,
      sell_signals: 1,
      trade_signals: 5,
      data_push_reason: 'stable stream'
    },
    data_push: {
      subscription: 'depth@binance',
      symbol: 'BTCUSDT',
      last_data_timestamp: '2024-05-01T00:02:03Z',
      status_reason: '连接正常'
    },
    stop_levels: {
      stop_loss_enabled: true,
      stop_loss_price: 101.23,
      take_profit_enabled: false,
      take_profit_price: null
    },
    logs: runtimeLogs
  }
};

const domMetrics = buildDomRuntimeMetrics(runtimeDetail);

assertEqual(domMetrics.isReceivingData, true, 'Receiving state should prefer summary boolean strings');
assertEqual(domMetrics.receivingReason, '连接正常', 'Receiving reason should resolve from data push state');
assertEqual(domMetrics.awaitingData, false, 'Awaiting should disable when data is already being received');
assertEqual(domMetrics.dataPushSubscription, 'depth@binance', 'Subscription should read from nested state');
assertEqual(domMetrics.dataPushSymbol, 'BTCUSDT', 'Symbol should read from nested state');
assert(domMetrics.dataPushLastTimestamp !== null, 'Last timestamp should parse into human readable form');
assertEqual(domMetrics.runtimeSeconds, 15, 'Runtime seconds should parse numeric strings');
assertEqual(domMetrics.domMessages, 50, 'DOM message count should parse numeric strings');
assertEqual(domMetrics.thresholdHits, 3, 'Threshold hits should come from summary when available');
assertEqual(domMetrics.buySignals, 2, 'Buy signals should use summary-provided counts');
assertEqual(domMetrics.sellSignals, 1, 'Sell signals should use summary-provided counts');
assertEqual(domMetrics.tradeSignals, 5, 'Trade signals should use summary-provided counts');
assertEqual(domMetrics.stopLossEnabled, true, 'Stop loss enabled should resolve from stop level values');
assertEqual(domMetrics.stopLossPrice, 101.23, 'Stop loss price should parse decimal strings');
assertEqual(domMetrics.takeProfitEnabled, false, 'Take profit enabled should parse falsey strings');
assertEqual(domMetrics.takeProfitPrice, null, 'Take profit price should remain null when missing');

assertEqual(domMetrics.dataFeedLogs.length, 20, 'Data feed logs should be capped at the latest 20 entries');
const firstLog = domMetrics.dataFeedLogs[0];
assertEqual(firstLog?.id, 'log-21', 'Most recent logs should appear first');
assertEqual(firstLog?.level, 'ERROR', 'Log level should be uppercased');
assert(
  firstLog?.timestamp?.includes('2024') ?? false,
  'ISO timestamps should be converted to locale strings'
);

const lastLog = domMetrics.dataFeedLogs[domMetrics.dataFeedLogs.length - 1];
assertEqual(lastLog?.id, 'log-2', 'Oldest logs within the trimmed set should appear last');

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
  'Awaiting DOM data… (连接正常)',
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
awaitingDetail.snapshot.summary = {
  ...awaitingDetail.snapshot.summary,
  is_receiving_data: false,
  awaiting_data: true
};
const awaitingDomMetrics = buildDomRuntimeMetrics(awaitingDetail);
assertEqual(awaitingDomMetrics.awaitingData, true, 'Awaiting should remain true when feed active but no DOM received');

const tradeSignalAliasDetail = JSON.parse(JSON.stringify(runtimeDetail)) as StrategyRuntimeDetail;
tradeSignalAliasDetail.snapshot.summary = {
  ...tradeSignalAliasDetail.snapshot.summary,
  trade_signals: null,
  trades_sent: '12'
};
tradeSignalAliasDetail.snapshot.trade_signals = undefined;
tradeSignalAliasDetail.snapshot.trades_sent = '12';
const tradeSignalAliasMetrics = buildDomRuntimeMetrics(tradeSignalAliasDetail);
assertEqual(tradeSignalAliasMetrics.tradeSignals, 12, 'Trade signals should accept alias keys such as trades_sent');
const formattedTradeSignals = new Intl.NumberFormat('en-US', {
  maximumFractionDigits: 0,
  minimumFractionDigits: 0
}).format(tradeSignalAliasMetrics.tradeSignals ?? 0);
assertEqual(formattedTradeSignals, '12', 'Trade signals should format as whole numbers for display');

const dataFeedHint = formatDataFeedHint(domMetrics);
assert(dataFeedHint?.includes('接收中'), 'Active feed hint should include 接收中 state');
assert(
  dataFeedHint?.includes('订阅 depth@binance'),
  'Active feed hint should include subscription label'
);
assert(
  dataFeedHint?.includes('标的 BTCUSDT'),
  'Active feed hint should include symbol label'
);
assert(dataFeedHint?.includes('最近 20 条'), 'Active feed hint should reference trimmed log count');

const disabledFeedHint = formatDataFeedHint({
  ...domMetrics,
  receivingReason: '手动暂停',
  awaitingData: false,
  isReceivingData: false,
  dataFeedLogs: []
});
assertEqual(
  disabledFeedHint,
  '未接收 · 手动暂停 · 订阅 depth@binance · 标的 BTCUSDT · 上次DOM ' + (domMetrics.dataPushLastTimestamp ?? ''),
  'Disabled feed hint should surface inactive state and reason'
);

const duplicateSnapshotLogs: StrategyRuntimeDetail = {
  strategyId: 'duplicate/dom',
  status: { active: true, enabled: true },
  snapshot: {
    summary: {},
    data_push: null,
    stop_levels: null,
    logs: [
      {
        id: 'dup-1',
        level: 'info',
        message: 'first-entry',
        timestamp: '2024-05-02T10:00:00Z'
      },
      {
        id: 'dup-2',
        level: 'error',
        message: 'second-entry',
        timestamp: '2024-05-02T10:01:00Z'
      }
    ]
  }
};

const duplicateSnapshotMetrics = buildDomRuntimeMetrics(duplicateSnapshotLogs);
assertEqual(
  duplicateSnapshotMetrics.dataFeedLogs.length,
  duplicateSnapshotLogs.snapshot.logs?.length ?? 0,
  'Snapshot logs should only be included once when building runtime metrics'
);
const dedupedMessages = new Set(duplicateSnapshotMetrics.dataFeedLogs.map((entry) => entry.message));
assertEqual(
  dedupedMessages.size,
  duplicateSnapshotMetrics.dataFeedLogs.length,
  'Runtime metric logs should avoid duplicate entries from the snapshot source'
);

console.log('Runtime metrics tests passed');
