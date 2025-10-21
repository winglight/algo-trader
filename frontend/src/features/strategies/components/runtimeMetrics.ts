import type { StrategyRuntimeDetail } from '@features/dashboard/types';

export type RuntimeLogTone = 'info' | 'warning' | 'error' | 'success' | 'debug' | 'neutral';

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
  receivingCause: string | null;
  receivingCauseCode: string | null;
  awaitingData: boolean;
  dataPushSubscription: string | null;
  dataPushSymbol: string | null;
  dataPushLastTimestamp: string | null;
  runtimeSeconds: number | null;
  domMessages: number | null;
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

const normalizeLogTone = (value: string | null | undefined): RuntimeLogTone => {
  if (!value) {
    return 'info';
  }
  const normalized = value.trim().toLowerCase();
  if (!normalized) {
    return 'info';
  }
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
  if (['neutral', 'info', 'notice'].includes(normalized)) {
    return normalized === 'neutral' ? 'neutral' : 'info';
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

const parseLogTimestampValue = (value: unknown): number | null => {
  if (typeof value === 'number' && Number.isFinite(value)) {
    if (value > 1e12) {
      return value;
    }
    if (value > 1e9) {
      return value * 1000;
    }
    return null;
  }
  if (typeof value === 'string') {
    const trimmed = value.trim();
    if (!trimmed) {
      return null;
    }
    const parsedDate = Date.parse(trimmed);
    if (!Number.isNaN(parsedDate)) {
      return parsedDate;
    }
    const parsedNumber = Number(trimmed);
    if (Number.isFinite(parsedNumber)) {
      if (parsedNumber > 1e12) {
        return parsedNumber;
      }
      if (parsedNumber > 1e9) {
        return parsedNumber * 1000;
      }
    }
  }
  return null;
};

const parseDataFeedLogs = (...sources: unknown[]): RuntimeLogEntry[] => {
  const entries: { entry: RuntimeLogEntry; timestampValue: number | null; order: number }[] = [];
  let order = 0;
  for (const source of sources) {
    if (!Array.isArray(source)) {
      continue;
    }
    for (const item of source) {
      if (!item || typeof item !== 'object') {
        continue;
      }
      const record = item as Record<string, unknown>;
      const levelText = toStringOrNull(record.level) ?? 'INFO';
      const tone = normalizeLogTone((record.tone as string | null | undefined) ?? levelText);
      const timestampRaw = record.timestamp;
      const timestamp = parseLogTimestamp(timestampRaw);
      const timestampValue = parseLogTimestampValue(timestampRaw);
      const message = toStringOrNull(record.message) ?? '';
      const details = parseLogDetails(record.details);
      entries.push({
        entry: {
          id: toStringOrNull(record.id) ?? `log-${entries.length}`,
          level: levelText.toUpperCase(),
          tone,
          timestamp,
          message,
          details
        },
        timestampValue,
        order
      });
      order += 1;
    }
  }

  return entries
    .sort((left, right) => {
      if (left.timestampValue !== null && right.timestampValue !== null) {
        if (right.timestampValue !== left.timestampValue) {
          return right.timestampValue - left.timestampValue;
        }
      } else if (left.timestampValue !== null) {
        return -1;
      } else if (right.timestampValue !== null) {
        return 1;
      }
      return right.order - left.order;
    })
    .map((item) => item.entry);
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

const combineReasonAndCause = (
  reason: string | null | undefined,
  cause: string | null | undefined
): string | null => {
  const normalizedReason = typeof reason === 'string' ? reason.trim() : '';
  const normalizedCause = typeof cause === 'string' ? cause.trim() : '';

  if (!normalizedReason && !normalizedCause) {
    return null;
  }

  if (normalizedReason && normalizedCause) {
    const lowerReason = normalizedReason.toLowerCase();
    const lowerCause = normalizedCause.toLowerCase();
    if (lowerReason.includes(lowerCause)) {
      return normalizedReason;
    }
    return `${normalizedReason} · ${normalizedCause}`;
  }

  return normalizedReason || normalizedCause;
};

const resolveReceivingDescriptor = (metrics: DomRuntimeMetricsViewModel): string | null =>
  combineReasonAndCause(metrics.receivingReason, metrics.receivingCause);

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
  const descriptor = resolveReceivingDescriptor(metrics);
  if (metrics.awaitingData) {
    return descriptor ? `Awaiting DOM data… (${descriptor})` : 'Awaiting DOM data…';
  }
  if (metrics.isReceivingData === false) {
    return descriptor ? `No — ${descriptor}` : 'No';
  }
  return descriptor ?? '—';
};

export const formatDataFeedHint = (metrics: DomRuntimeMetricsViewModel): string | null => {
  const parts: string[] = [];

  if (metrics.isReceivingData === true) {
    parts.push('接收中');
  } else if (metrics.awaitingData) {
    parts.push('等待DOM数据…');
  } else {
    parts.push('未接收');
  }

  const descriptor = resolveReceivingDescriptor(metrics);
  if (descriptor) {
    parts.push(metrics.awaitingData ? `原因 ${descriptor}` : descriptor);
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
    parts.push(`最近 ${metrics.dataFeedLogs.length} 条`);
  }

  return parts.length ? parts.join(' · ') : null;
};

export const buildDomRuntimeMetrics = (
  runtime: StrategyRuntimeDetail | null
): DomRuntimeMetricsViewModel => {
  const snapshot = runtime?.snapshot ?? null;
  const summary = snapshot?.summary ?? null;
  const getSummaryValue = (key: string): unknown => (summary ? summary[key] : undefined);
  const dataPush = snapshot?.data_push ?? null;
  const getDataPushValue = (key: string): unknown => (dataPush ? dataPush[key] : undefined);
  const stopLevels = snapshot?.stop_levels ?? null;
  const getStopLevelValue = (key: string): unknown => (stopLevels ? stopLevels[key] : undefined);
  const logsSource = Array.isArray(snapshot?.logs) ? (snapshot?.logs as unknown[]) : undefined;

  const isReceivingData = pickBoolean(
    getSummaryValue('is_receiving_data'),
    snapshot?.is_receiving_data,
    getDataPushValue('is_receiving_data'),
    getSummaryValue('isReceivingData')
  );

  const receivingReason = pickString(
    getDataPushValue('status_reason'),
    getSummaryValue('data_push_reason'),
    getSummaryValue('receiving_reason')
  );

  const receivingCause = pickString(
    getDataPushValue('status_cause'),
    getSummaryValue('data_push_cause'),
    getSummaryValue('receiving_cause')
  );

  const receivingCauseCode = pickString(
    getDataPushValue('status_cause_code'),
    getSummaryValue('data_push_cause_code'),
    getSummaryValue('receiving_cause_code')
  );

  const awaitingDataRaw =
    pickBoolean(
      snapshot?.awaiting_data,
      getSummaryValue('awaiting_data')
    ) ?? false;

  const awaitingData = awaitingDataRaw && isReceivingData !== true;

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

  const domMessages = pickNumber(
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
    getStopLevelValue('stop_loss_enabled'),
    getSummaryValue('sl_enabled'),
    snapshot?.sl_enabled,
    getSummaryValue('stop_loss_enabled')
  );

  const stopLossPrice = pickNumber(
    getStopLevelValue('stop_loss_price'),
    getSummaryValue('sl_price'),
    snapshot?.sl_price,
    getSummaryValue('stop_loss_price')
  );

  const takeProfitEnabled = pickBoolean(
    getStopLevelValue('take_profit_enabled'),
    getSummaryValue('tp_enabled'),
    snapshot?.tp_enabled,
    getSummaryValue('take_profit_enabled')
  );

  const takeProfitPrice = pickNumber(
    getStopLevelValue('take_profit_price'),
    getSummaryValue('tp_price'),
    snapshot?.tp_price,
    getSummaryValue('take_profit_price')
  );

  const dataFeedLogsRaw = parseDataFeedLogs(
    logsSource,
    snapshot?.data_push_logs,
    getDataPushValue('logs'),
    getSummaryValue('data_push_logs')
  );

  const dataFeedLogs = dataFeedLogsRaw.slice(0, 20);

  return {
    isReceivingData,
    receivingReason,
    receivingCause,
    receivingCauseCode,
    awaitingData,
    dataPushSubscription,
    dataPushSymbol,
    dataPushLastTimestamp,
    runtimeSeconds,
    domMessages,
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

