import type { StrategyRuntimeDetail } from '@features/dashboard/types';

export type RuntimeLogTone = 'info' | 'warning' | 'error' | 'success' | 'debug';

export interface RuntimeLogDetailEntry {
  key: string;
  value: string;
}

export interface RuntimeLogEntry {
  id: string;
  level: string;
  tone: RuntimeLogTone;
  timestamp: string | null;
  message: string;
  details: RuntimeLogDetailEntry[];
}

export interface DomRuntimeMetricsViewModel {
  isReceivingData: boolean | null;
  receivingReason: string | null;
  awaitingData: boolean;
  dataPushActive: boolean;
  dataPushEnabled: boolean;
  dataPushSubscription: string | null;
  dataPushSymbol: string | null;
  dataPushLastTimestamp: string | null;
  runtimeSeconds: number | null;
  processedCount: number | null;
  thresholdHits: number | null;
  buySignals: number | null;
  sellSignals: number | null;
  stopLossEnabled: boolean | null;
  stopLossPrice: number | null;
  takeProfitEnabled: boolean | null;
  takeProfitPrice: number | null;
  dataFeedLogs: RuntimeLogEntry[];
}

const toNumberOrNull = (value: unknown): number | null => {
  if (value === null || value === undefined) {
    return null;
  }
  if (typeof value === 'number') {
    return Number.isFinite(value) ? value : null;
  }
  if (typeof value === 'string') {
    const trimmed = value.trim();
    if (!trimmed) {
      return null;
    }
    const parsed = Number(trimmed);
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
};

const toBooleanOrNull = (value: unknown): boolean | null => {
  if (value === null || value === undefined) {
    return null;
  }
  if (typeof value === 'boolean') {
    return value;
  }
  if (typeof value === 'number') {
    if (Number.isNaN(value)) {
      return null;
    }
    if (value === 1) {
      return true;
    }
    if (value === 0) {
      return false;
    }
  }
  if (typeof value === 'string') {
    const normalized = value.trim().toLowerCase();
    if (!normalized) {
      return null;
    }
    if (['true', '1', 'yes', 'y', 'on', 'enabled', 'active'].includes(normalized)) {
      return true;
    }
    if (['false', '0', 'no', 'n', 'off', 'disabled', 'inactive'].includes(normalized)) {
      return false;
    }
  }
  return null;
};

const toStringOrNull = (value: unknown): string | null => {
  if (typeof value === 'string') {
    const trimmed = value.trim();
    return trimmed ? trimmed : null;
  }
  if (typeof value === 'number') {
    if (!Number.isFinite(value)) {
      return null;
    }
    return value.toString();
  }
  return null;
};

const pickNumber = (...values: unknown[]): number | null => {
  for (const value of values) {
    const parsed = toNumberOrNull(value);
    if (parsed !== null) {
      return parsed;
    }
  }
  return null;
};

const pickBoolean = (...values: unknown[]): boolean | null => {
  for (const value of values) {
    const parsed = toBooleanOrNull(value);
    if (parsed !== null) {
      return parsed;
    }
  }
  return null;
};

const pickString = (...values: unknown[]): string | null => {
  for (const value of values) {
    const parsed = toStringOrNull(value);
    if (parsed !== null) {
      return parsed;
    }
  }
  return null;
};

const normalizeLogTone = (level: string): RuntimeLogTone => {
  const normalized = level.trim().toLowerCase();
  if (['error', 'err', 'fatal', 'critical', 'severe'].includes(normalized)) {
    return 'error';
  }
  if (['warn', 'warning', 'caution'].includes(normalized)) {
    return 'warning';
  }
  if (['success', 'ok', 'passed', 'pass'].includes(normalized)) {
    return 'success';
  }
  if (['debug', 'trace', 'verbose'].includes(normalized)) {
    return 'debug';
  }
  return 'info';
};

const parseLogTimestamp = (value: unknown): string | null => {
  if (typeof value === 'string') {
    const trimmed = value.trim();
    if (!trimmed) {
      return null;
    }
    try {
      const date = new Date(trimmed);
      if (Number.isNaN(date.getTime())) {
        return trimmed;
      }
      return date.toLocaleString('zh-CN', { hour12: false });
    } catch (error) {
      return trimmed;
    }
  }
  if (typeof value === 'number' && Number.isFinite(value)) {
    const milliseconds = value > 1e12 ? value : value > 1e9 ? value * 1000 : null;
    if (milliseconds !== null) {
      const formatted = new Date(milliseconds).toLocaleString('zh-CN', { hour12: false });
      return formatted;
    }
    return value.toString();
  }
  return null;
};

const parseDomTimestamp = (value: unknown): string | null => {
  const parsed = parseLogTimestamp(value);
  if (parsed) {
    return parsed;
  }
  if (typeof value === 'number' && Number.isFinite(value) && value > 0) {
    return new Date(value * 1000).toLocaleString('zh-CN', { hour12: false });
  }
  return null;
};

const parseLogDetails = (value: unknown): RuntimeLogDetailEntry[] => {
  if (!value) {
    return [];
  }
  if (Array.isArray(value)) {
    const details: RuntimeLogDetailEntry[] = [];
    for (const entry of value) {
      if (!entry) {
        continue;
      }
      if (Array.isArray(entry) && entry.length >= 2) {
        const [key, detailValue] = entry;
        const detail = toStringOrNull(detailValue) ?? '—';
        details.push({ key: toStringOrNull(key) ?? 'detail', value: detail });
        continue;
      }
      if (typeof entry === 'object') {
        const record = entry as Record<string, unknown>;
        for (const [key, detailValue] of Object.entries(record)) {
          details.push({ key, value: toStringOrNull(detailValue) ?? '—' });
        }
        continue;
      }
      const fallback = toStringOrNull(entry);
      if (fallback) {
        details.push({ key: 'detail', value: fallback });
      }
    }
    return details;
  }
  if (typeof value === 'object') {
    return Object.entries(value as Record<string, unknown>).map(([key, detailValue]) => ({
      key,
      value: toStringOrNull(detailValue) ?? '—'
    }));
  }
  const fallback = toStringOrNull(value);
  return fallback ? [{ key: 'detail', value: fallback }] : [];
};

const parseDataFeedLogs = (...sources: unknown[]): RuntimeLogEntry[] => {
  const entries: RuntimeLogEntry[] = [];
  for (const source of sources) {
    if (!Array.isArray(source)) {
      continue;
    }
    for (const item of source) {
      if (!item || typeof item !== 'object') {
        continue;
      }
      const record = item as Record<string, unknown>;
      const levelText = toStringOrNull(record.level) ?? 'info';
      const tone = normalizeLogTone(levelText);
      const timestamp = parseLogTimestamp(record.timestamp);
      const message = toStringOrNull(record.message) ?? '';
      const details = parseLogDetails(record.details);
      entries.push({
        id: `log-${entries.length}`,
        level: levelText.toUpperCase(),
        tone,
        timestamp,
        message,
        details
      });
    }
  }
  return entries;
};

const formatInteger = (value: number): string =>
  new Intl.NumberFormat('en-US', {
    maximumFractionDigits: 0,
    minimumFractionDigits: 0
  }).format(value);

export const formatRuntimeSeconds = (value: number | null | undefined): string => {
  if (value === null || value === undefined) {
    return '—';
  }
  if (!Number.isFinite(value)) {
    return value.toString();
  }
  const normalized = Math.max(0, Math.round(value));
  return formatInteger(normalized);
};

const formatUsd = (value: number): string =>
  new Intl.NumberFormat('en-US', {
    style: 'currency',
    currency: 'USD',
    minimumFractionDigits: 2,
    maximumFractionDigits: 2
  }).format(value);

export const formatStopPrice = (
  enabled: boolean | null,
  price: number | null | undefined
): string => {
  if (enabled === false) {
    return '未启用';
  }
  if (price === null || price === undefined) {
    return '—';
  }
  if (!Number.isFinite(price)) {
    return price.toString();
  }
  return formatUsd(price);
};

export const formatReceivingStatus = (metrics: DomRuntimeMetricsViewModel): string => {
  if (metrics.isReceivingData === true) {
    return 'Yes';
  }
  if (metrics.awaitingData) {
    return metrics.receivingReason
      ? `Awaiting DOM data… (${metrics.receivingReason})`
      : 'Awaiting DOM data…';
  }
  if (metrics.isReceivingData === false) {
    return metrics.receivingReason ? `No — ${metrics.receivingReason}` : 'No';
  }
  return metrics.receivingReason ?? '—';
};

export const formatDataFeedHint = (metrics: DomRuntimeMetricsViewModel): string | null => {
  const parts: string[] = [];

  if (metrics.dataPushActive) {
    parts.push('推送中');
  } else if (metrics.dataPushEnabled) {
    parts.push('待激活');
  } else {
    parts.push('未启用');
  }

  if (metrics.awaitingData) {
    parts.push('等待DOM数据…');
  } else if (!metrics.dataPushActive && metrics.receivingReason) {
    parts.push(`原因 ${metrics.receivingReason}`);
  }

  if (metrics.dataPushSubscription) {
    parts.push(`订阅 ${metrics.dataPushSubscription}`);
  }

  if (metrics.dataPushSymbol) {
    parts.push(`标的 ${metrics.dataPushSymbol}`);
  }

  if (metrics.dataPushLastTimestamp) {
    parts.push(`上次DOM ${metrics.dataPushLastTimestamp}`);
  }

  if (metrics.dataFeedLogs.length) {
    parts.push(`最新 ${metrics.dataFeedLogs.length} 条`);
  }

  if (!parts.length) {
    return null;
  }

  return parts.join(' · ');
};

export const buildDomRuntimeMetrics = (
  runtime: StrategyRuntimeDetail | null
): DomRuntimeMetricsViewModel => {
  const snapshot = runtime?.snapshot ?? null;
  const summary = (snapshot?.summary ?? null) as Record<string, unknown> | null;
  const getSummaryValue = (key: string): unknown => (summary ? summary[key] : undefined);
  const dataPush =
    snapshot && typeof snapshot.data_push === 'object' && snapshot.data_push !== null
      ? (snapshot.data_push as Record<string, unknown>)
      : null;
  const getDataPushValue = (key: string): unknown => (dataPush ? dataPush[key] : undefined);

  const isReceivingData = pickBoolean(
    getSummaryValue('is_receiving_data'),
    snapshot?.is_receiving_data,
    getDataPushValue('is_receiving_data'),
    getSummaryValue('isReceivingData')
  );

  const receivingReason = pickString(
    snapshot?.data_push_reason,
    getDataPushValue('status_reason'),
    getSummaryValue('data_push_reason'),
    getSummaryValue('receiving_reason')
  );

  const dataPushActive =
    pickBoolean(
      getDataPushValue('active'),
      getDataPushValue('enabled'),
      getSummaryValue('data_push_active'),
      getSummaryValue('data_push_enabled')
    ) ?? false;

  const dataPushEnabled =
    pickBoolean(
      getDataPushValue('enabled'),
      getSummaryValue('data_push_enabled'),
      getSummaryValue('data_push_active')
    ) ?? dataPushActive;

  const awaitingDataRaw =
    pickBoolean(
      getDataPushValue('awaiting_data'),
      snapshot?.awaiting_data,
      getSummaryValue('awaiting_data')
    ) ?? false;

  const awaitingData = awaitingDataRaw && dataPushActive && isReceivingData !== true;

  const dataPushSubscription = pickString(
    getDataPushValue('subscription'),
    getSummaryValue('data_push_subscription')
  );

  const dataPushSymbol = pickString(
    getDataPushValue('symbol'),
    getSummaryValue('data_push_symbol'),
    summary?.primary_symbol
  );

  const dataPushLastTimestamp = parseDomTimestamp(
    getDataPushValue('last_data_timestamp') ?? getSummaryValue('last_data_timestamp')
  );

  const runtimeSeconds = pickNumber(
    getSummaryValue('runtime_seconds'),
    snapshot?.runtime_seconds,
    getSummaryValue('runtimeSeconds')
  );

  const processedCount = pickNumber(
    getSummaryValue('processed_count'),
    snapshot?.processed_count,
    getSummaryValue('signals_processed'),
    snapshot?.signals_processed
  );

  const thresholdHits = pickNumber(
    getSummaryValue('threshold_hits'),
    snapshot?.threshold_hits,
    getSummaryValue('threshold_triggers')
  );

  const buySignals = pickNumber(
    getSummaryValue('buy_signals'),
    snapshot?.buy_signals,
    getSummaryValue('signals_buy'),
    snapshot?.signals_buy
  );

  const sellSignals = pickNumber(
    getSummaryValue('sell_signals'),
    snapshot?.sell_signals,
    getSummaryValue('signals_sell'),
    snapshot?.signals_sell
  );

  const stopLossEnabled = pickBoolean(
    getSummaryValue('sl_enabled'),
    snapshot?.sl_enabled,
    getSummaryValue('stop_loss_enabled')
  );

  const stopLossPrice = pickNumber(
    getSummaryValue('sl_price'),
    snapshot?.sl_price,
    getSummaryValue('stop_loss_price')
  );

  const takeProfitEnabled = pickBoolean(
    getSummaryValue('tp_enabled'),
    snapshot?.tp_enabled,
    getSummaryValue('take_profit_enabled')
  );

  const takeProfitPrice = pickNumber(
    getSummaryValue('tp_price'),
    snapshot?.tp_price,
    getSummaryValue('take_profit_price')
  );

  const dataFeedLogsRaw = parseDataFeedLogs(
    snapshot?.data_push_logs,
    getDataPushValue('logs'),
    getSummaryValue('data_push_logs'),
    snapshot?.logs
  );

  const dataFeedLogs =
    dataFeedLogsRaw.length > 20 ? dataFeedLogsRaw.slice(dataFeedLogsRaw.length - 20) : dataFeedLogsRaw;

  return {
    isReceivingData,
    receivingReason,
    awaitingData,
    dataPushActive,
    dataPushEnabled,
    dataPushSubscription,
    dataPushSymbol,
    dataPushLastTimestamp,
    runtimeSeconds,
    processedCount,
    thresholdHits,
    buySignals,
    sellSignals,
    stopLossEnabled,
    stopLossPrice,
    takeProfitEnabled,
    takeProfitPrice,
    dataFeedLogs
  };
};

