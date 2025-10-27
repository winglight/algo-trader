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

export interface RuntimeOrderExecutionEntry {
  id: string;
  symbol: string | null;
  side: string | null;
  quantity: string | null;
  status: string | null;
  timestamp: string | null;
  submittedAt: string | null;
  filledAt: string | null;
  message: string;
}

export interface DomRuntimeMetricsViewModel {
  isReceivingData: boolean | null;
  receivingReason: string | null;
  receivingCause: string | null;
  receivingCauseCode: string | null;
  dataLabel: string;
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

export interface RuntimeMetricItem {
  key: string;
  label: string;
  value: string;
}

export interface KlineRuntimePhaseViewModel {
  key: string;
  title: string;
  status: string | null;
  statusDescriptor: string | null;
  statusTone: RuntimeLogTone;
  metrics: RuntimeMetricItem[];
  logs: RuntimeLogEntry[];
  orderExecutions: RuntimeOrderExecutionEntry[];
}

export interface KlineRuntimeMetricsViewModel {
  interval: string | null;
  intervalLabel: string | null;
  phases: KlineRuntimePhaseViewModel[];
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

const formatDetailValue = (value: unknown): string | null => {
  if (value === null || value === undefined) {
    return null;
  }
  if (typeof value === 'string') {
    const trimmed = value.trim();
    return trimmed ? trimmed : null;
  }
  if (typeof value === 'number') {
    if (!Number.isFinite(value)) {
      return value.toString();
    }
    return value.toString();
  }
  if (typeof value === 'boolean') {
    return value ? 'true' : 'false';
  }
  if (value instanceof Date) {
    return value.toISOString();
  }
  if (Array.isArray(value)) {
    const parts = value
      .map((item) => formatDetailValue(item))
      .filter((item): item is string => Boolean(item));
    return parts.length ? parts.join(', ') : null;
  }
  if (typeof value === 'object') {
    try {
      return JSON.stringify(value);
    } catch (error) {
      return '[object]';
    }
  }
  return String(value);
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
        const detail = formatDetailValue(detailValue) ?? '—';
        details.push({ key: toStringOrNull(key) ?? 'detail', value: detail });
        continue;
      }
      if (typeof entry === 'object') {
        const record = entry as Record<string, unknown>;
        for (const [key, detailValue] of Object.entries(record)) {
          details.push({ key, value: formatDetailValue(detailValue) ?? '—' });
        }
        continue;
      }
      const fallback = formatDetailValue(entry);
      if (fallback) {
        details.push({ key: 'detail', value: fallback });
      }
    }
    return details;
  }
  if (typeof value === 'object') {
    return Object.entries(value as Record<string, unknown>).map(([key, detailValue]) => ({
      key,
      value: formatDetailValue(detailValue) ?? '—'
    }));
  }
  const fallback = formatDetailValue(value);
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

interface ParsedRuntimeLogEntry {
  entry: RuntimeLogEntry;
  raw: Record<string, unknown>;
  timestampValue: number | null;
  order: number;
}

const parseLogEntries = (...sources: unknown[]): ParsedRuntimeLogEntry[] => {
  const entries: ParsedRuntimeLogEntry[] = [];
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
        raw: record,
        timestampValue,
        order
      });
      order += 1;
    }
  }

  entries.sort((left, right) => {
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
  });

  return entries;
};

const parseDataFeedLogs = (...sources: unknown[]): RuntimeLogEntry[] =>
  parseLogEntries(...sources).map((item) => item.entry);

const gatherFieldValues = (
  sources: Array<Record<string, unknown> | null | undefined>,
  keys: string[]
): unknown[] => {
  const values: unknown[] = [];
  for (const key of keys) {
    for (const source of sources) {
      if (!source) {
        continue;
      }
      if (key in source) {
        values.push(source[key]);
      }
    }
  }
  return values;
};

const normalizeOrderText = (value: string | null): string | null => {
  if (!value) {
    return null;
  }
  const trimmed = value.trim();
  if (!trimmed) {
    return null;
  }
  return trimmed.replace(/[_\s]+/g, ' ').toUpperCase();
};

const formatOrderQuantity = (...values: unknown[]): string | null => {
  for (const value of values) {
    const numeric = toNumberOrNull(value);
    if (numeric !== null) {
      return numeric.toLocaleString('en-US', {
        minimumFractionDigits: 0,
        maximumFractionDigits: 6
      });
    }
    if (typeof value === 'string') {
      const trimmed = value.trim();
      if (trimmed) {
        return trimmed;
      }
    }
  }
  return null;
};

const pickTimestampString = (...values: unknown[]): string | null => {
  for (const value of values) {
    const formatted = parseLogTimestamp(value);
    if (formatted) {
      return formatted;
    }
  }
  return null;
};

const normalizePhaseKey = (value: string): string => value.replace(/[^a-z0-9]+/gi, '').toLowerCase();

const KLINE_PHASE_LABELS: Record<string, string> = {
  subscription: '行情订阅',
  batch_aggregation: '批量聚合',
  signal_generation: '信号生成',
  order_execution: '订单执行'
};

const KLINE_PHASE_VARIANTS: Record<string, string[]> = {
  subscription: ['subscription', 'subscribe', 'data_subscription', 'market_subscription'],
  batch_aggregation: ['batch_aggregation', 'batch', 'aggregation', 'bar_builder', 'windowing'],
  signal_generation: ['signal_generation', 'signals', 'signal', 'strategy', 'decision'],
  order_execution: ['order_execution', 'execution', 'order', 'trade_execution', 'dispatch', 'dispatcher']
};

const KLINE_PHASE_SEARCH_KEYS = [
  'phases',
  'kline_phases',
  'kline',
  'pipeline',
  'stages',
  'kline_runtime',
  'workflow'
];

const humanizeRuntimeMetricLabel = (key: string): string => {
  const normalized = key.replace(/[_-]+/g, ' ').trim();
  if (!normalized) {
    return key;
  }
  return normalized
    .split(' ')
    .filter(Boolean)
    .map((token) => {
      if (token.length <= 3) {
        return token.toUpperCase();
      }
      return token.charAt(0).toUpperCase() + token.slice(1);
    })
    .join(' ');
};

const formatPhaseMetricValue = (value: unknown): string => {
  if (value === null || value === undefined) {
    return '—';
  }
  if (typeof value === 'number') {
    if (!Number.isFinite(value)) {
      return value.toString();
    }
    if (Number.isInteger(value)) {
      return formatInteger(value);
    }
    const abs = Math.abs(value);
    const maximumFractionDigits = abs >= 100 ? 0 : abs >= 10 ? 1 : abs >= 1 ? 2 : 4;
    return value.toLocaleString('en-US', {
      minimumFractionDigits: 0,
      maximumFractionDigits
    });
  }
  if (typeof value === 'boolean') {
    return value ? '是' : '否';
  }
  if (value instanceof Date) {
    return value.toISOString();
  }
  if (typeof value === 'string') {
    const trimmed = value.trim();
    if (!trimmed) {
      return '—';
    }
    const timestamp = parseLogTimestamp(trimmed);
    return timestamp ?? trimmed;
  }
  if (Array.isArray(value)) {
    return value.map((item) => formatPhaseMetricValue(item)).join(', ');
  }
  if (typeof value === 'object') {
    try {
      return JSON.stringify(value);
    } catch (error) {
      return '[object]';
    }
  }
  return String(value);
};

const determinePhaseTone = (status: string | null, descriptor: string | null): RuntimeLogTone => {
  const context = `${status ?? ''} ${descriptor ?? ''}`.toLowerCase();
  if (!context.trim()) {
    return 'info';
  }
  if (/(error|fail|fatal|halt|stop|broken|disconnect|rejected|timeout)/.test(context)) {
    return 'error';
  }
  if (/(warn|delay|pending|retry|recover|waiting|lag|degrad|backoff|reconnect|pause|paused)/.test(context)) {
    return 'warning';
  }
  if (/(success|ok|ready|active|running|healthy|synced|completed|connected|up to date)/.test(context)) {
    return 'success';
  }
  if (/(debug|trace|verbose)/.test(context)) {
    return 'debug';
  }
  if (/(neutral|info|idle)/.test(context)) {
    return 'neutral';
  }
  return 'info';
};

const isPlainObject = (value: unknown): value is Record<string, unknown> =>
  Boolean(value) && typeof value === 'object' && !Array.isArray(value) && !(value instanceof Date);

type PhaseSource = Record<string, unknown> | unknown[];

const collectPhaseSources = (
  snapshot: StrategyRuntimeDetail['snapshot'] | null | undefined
): PhaseSource[] => {
  if (!snapshot) {
    return [];
  }

  const sources: PhaseSource[] = [];
  const visited = new Set<unknown>();

  const addSource = (candidate: unknown, depth = 0) => {
    if (!candidate || depth > 4) {
      return;
    }
    if (visited.has(candidate)) {
      return;
    }
    if (Array.isArray(candidate)) {
      visited.add(candidate);
      sources.push(candidate);
      for (const item of candidate) {
        addSource(item, depth + 1);
      }
      return;
    }
    if (!isPlainObject(candidate)) {
      return;
    }
    visited.add(candidate);
    sources.push(candidate);

    const nestedKeys = new Set<string>([
      ...KLINE_PHASE_SEARCH_KEYS,
      'phases',
      'summary',
      'phase_summary',
      'phase_summaries',
      'phases_summary'
    ]);

    for (const key of nestedKeys) {
      if (key in candidate) {
        addSource(candidate[key], depth + 1);
      }
    }
  };

  const snapshotRecord = snapshot as Record<string, unknown>;
  addSource(snapshotRecord.summary ?? null);
  addSource(snapshotRecord);

  return sources;
};

const mergePhaseArrays = (existing: unknown[], incoming: unknown[]): unknown[] => {
  if (!existing.length) {
    return [...incoming];
  }
  if (!incoming.length) {
    return [...existing];
  }

  const deduped: unknown[] = [];
  const seen = new Set<string>();
  const combined = [...incoming, ...existing];

  for (const item of combined) {
    if (!item || typeof item !== 'object') {
      deduped.push(item);
      continue;
    }
    const record = item as Record<string, unknown>;
    const identifier =
      (typeof record.id === 'string' && `id:${record.id}`) ||
      (typeof record.key === 'string' && `key:${record.key}`) ||
      (typeof record.timestamp === 'string' && typeof record.message === 'string'
        ? `ts:${record.timestamp}-msg:${record.message}`
        : null);
    const marker = identifier ?? JSON.stringify(record);
    if (seen.has(marker)) {
      continue;
    }
    seen.add(marker);
    deduped.push(item);
  }

  return deduped;
};

const mergePhaseRecords = (records: Record<string, unknown>[]): Record<string, unknown> | null => {
  if (!records.length) {
    return null;
  }
  if (records.length === 1) {
    return { ...records[0] };
  }

  const merged: Record<string, unknown> = {};

  for (const record of records) {
    for (const [key, value] of Object.entries(record)) {
      if (value === undefined) {
        continue;
      }
      const existing = merged[key];
      if (Array.isArray(value)) {
        if (Array.isArray(existing)) {
          merged[key] = mergePhaseArrays(existing, value);
        } else {
          merged[key] = [...value];
        }
        continue;
      }
      if (isPlainObject(value)) {
        if (isPlainObject(existing)) {
          const nested = mergePhaseRecords([existing, value]);
          if (nested) {
            merged[key] = nested;
          }
        } else {
          merged[key] = mergePhaseRecords([value]) ?? {};
        }
        continue;
      }
      merged[key] = value;
    }
  }

  return merged;
};

const matchPhaseArrayEntry = (
  value: unknown,
  variants: string[]
): Record<string, unknown> | null => {
  if (!Array.isArray(value)) {
    return null;
  }
  for (const item of value) {
    if (!item || typeof item !== 'object') {
      continue;
    }
    const record = item as Record<string, unknown>;
    const keyCandidate =
      (typeof record.key === 'string' && record.key) ||
      (typeof record.id === 'string' && record.id) ||
      (typeof record.name === 'string' && record.name) ||
      (typeof record.phase === 'string' && record.phase) ||
      (typeof record.stage === 'string' && record.stage);
    if (typeof keyCandidate === 'string') {
      const normalizedCandidate = normalizePhaseKey(keyCandidate);
      const matches = variants.some((variant) => normalizedCandidate === normalizePhaseKey(variant));
      if (matches) {
        return record;
      }
    }
  }
  return null;
};

const findPhaseRecord = (
  snapshot: StrategyRuntimeDetail['snapshot'] | null | undefined,
  variants: string[]
): Record<string, unknown> | null => {
  if (!snapshot) {
    return null;
  }
  const matches: Record<string, unknown>[] = [];
  for (const source of collectPhaseSources(snapshot)) {
    if (Array.isArray(source)) {
      const matched = matchPhaseArrayEntry(source, variants);
      if (matched) {
        matches.push(matched);
      }
      continue;
    }
    for (const variant of variants) {
      const candidate = source[variant];
      if (!candidate) {
        continue;
      }
      if (Array.isArray(candidate)) {
        const matched = matchPhaseArrayEntry(candidate, variants);
        if (matched) {
          matches.push(matched);
        }
        continue;
      }
      if (isPlainObject(candidate)) {
        matches.push(candidate);
      }
    }
  }

  return mergePhaseRecords(matches);
};

const KLINE_METRIC_COLLECTION_KEYS = [
  'metrics',
  'summary',
  'stats',
  'counts',
  'timings',
  'durations',
  'averages',
  'totals',
  'latest',
  'last',
  'values'
];

const KLINE_METRIC_EXCLUDED_KEYS = new Set([
  'status',
  'state',
  'phase_status',
  'stage_status',
  'health',
  'status_reason',
  'status_cause',
  'status_cause_code',
  'reason',
  'cause',
  'message',
  'description',
  'logs',
  'log',
  'entries',
  'events',
  'history',
  'log_entries',
  'metric_order',
  'key',
  'id',
  'name'
]);

const collectPhaseMetrics = (record: Record<string, unknown>): RuntimeMetricItem[] => {
  const metrics = new Map<string, { label: string; value: string }>();
  const pushMetric = (key: string, value: unknown) => {
    const normalizedKey = key.trim();
    if (!normalizedKey) {
      return;
    }
    if (metrics.has(normalizedKey)) {
      return;
    }
    const formatted = formatPhaseMetricValue(value);
    if (formatted === '—') {
      return;
    }
    metrics.set(normalizedKey, {
      label: humanizeRuntimeMetricLabel(normalizedKey),
      value: formatted
    });
  };

  const metricOrder = Array.isArray(record.metric_order)
    ? (record.metric_order as unknown[])
        .map((item) => (typeof item === 'string' ? item : typeof item === 'number' ? String(item) : null))
        .filter((item): item is string => Boolean(item))
    : [];

  const addFromObject = (source: unknown) => {
    if (!source || typeof source !== 'object') {
      return;
    }
    for (const [key, value] of Object.entries(source as Record<string, unknown>)) {
      if (value === undefined) {
        continue;
      }
      if (value && typeof value === 'object' && !Array.isArray(value) && !(value instanceof Date)) {
        continue;
      }
      pushMetric(key, value);
    }
  };

  for (const key of KLINE_METRIC_COLLECTION_KEYS) {
    if (key in record) {
      addFromObject(record[key]);
    }
  }

  for (const [key, value] of Object.entries(record)) {
    if (KLINE_METRIC_EXCLUDED_KEYS.has(key)) {
      continue;
    }
    if (value === undefined) {
      continue;
    }
    if (value && typeof value === 'object' && !Array.isArray(value) && !(value instanceof Date)) {
      continue;
    }
    pushMetric(key, value);
  }

  const used = new Set<string>();
  const ordered: RuntimeMetricItem[] = [];
  for (const key of metricOrder) {
    const entry = metrics.get(key);
    if (!entry) {
      continue;
    }
    ordered.push({ key, label: entry.label, value: entry.value });
    used.add(key);
  }

  const remaining = Array.from(metrics.entries()).filter(([key]) => !used.has(key));
  remaining.sort((left, right) => left[1].label.localeCompare(right[1].label, 'zh-CN'));
  for (const [key, entry] of remaining) {
    ordered.push({ key, label: entry.label, value: entry.value });
  }

  return ordered;
};

const collectPhaseLogs = (record: Record<string, unknown> | null): RuntimeLogEntry[] => {
  if (!record) {
    return [];
  }
  const logs = parseLogEntries(
    record.logs,
    record.log_entries,
    record.logHistory,
    record.history,
    record.events,
    record.entries
  );
  return logs.slice(0, 20).map((item) => item.entry);
};

const collectOrderExecutions = (
  record: Record<string, unknown> | null
): RuntimeOrderExecutionEntry[] => {
  if (!record) {
    return [];
  }

  const parsedLogs = parseLogEntries(
    record.logs,
    record.log_entries,
    record.logHistory,
    record.history,
    record.events,
    record.entries,
    record.orders
  );

  const executions: RuntimeOrderExecutionEntry[] = [];

  for (const parsed of parsedLogs) {
    const { raw, entry } = parsed;
    const detailsSource = isPlainObject(raw.details) ? (raw.details as Record<string, unknown>) : null;
    const orderSource = detailsSource && isPlainObject(detailsSource.order)
      ? (detailsSource.order as Record<string, unknown>)
      : null;
    const executionSource = detailsSource && isPlainObject(detailsSource.execution)
      ? (detailsSource.execution as Record<string, unknown>)
      : null;
    const payloadSource = detailsSource && isPlainObject(detailsSource.payload)
      ? (detailsSource.payload as Record<string, unknown>)
      : null;
    const contextSource = detailsSource && isPlainObject(detailsSource.context)
      ? (detailsSource.context as Record<string, unknown>)
      : null;
    const dataSource = detailsSource && isPlainObject(detailsSource.data)
      ? (detailsSource.data as Record<string, unknown>)
      : null;

    const sources = [
      orderSource,
      executionSource,
      payloadSource,
      dataSource,
      contextSource,
      detailsSource,
      raw
    ].filter((candidate): candidate is Record<string, unknown> => Boolean(candidate));

    const orderId = pickString(
      ...gatherFieldValues(sources, ['order_id', 'orderId', 'client_order_id', 'cl_ord_id', 'id'])
    );
    const symbol = pickString(
      ...gatherFieldValues(sources, ['symbol', 'ticker', 'instrument', 'contract', 'asset', 'pair'])
    );
    const side = pickString(
      ...gatherFieldValues(sources, ['side', 'order_side', 'direction', 'action', 'position'])
    );
    const quantity = formatOrderQuantity(
      ...gatherFieldValues(sources, [
        'quantity',
        'qty',
        'order_qty',
        'size',
        'order_size',
        'filled_quantity',
        'filled_qty',
        'amount'
      ])
    );
    const status = pickString(
      ...gatherFieldValues(sources, ['status', 'state', 'order_status', 'result', 'outcome'])
    );
    const submittedAt = pickTimestampString(
      ...gatherFieldValues(sources, [
        'submitted_at',
        'created_at',
        'sent_at',
        'placed_at',
        'submittedAt',
        'createdAt'
      ])
    );
    const filledAt = pickTimestampString(
      ...gatherFieldValues(sources, [
        'filled_at',
        'executed_at',
        'completed_at',
        'done_at',
        'matched_at',
        'filledAt',
        'executedAt'
      ])
    );
    const timestamp =
      entry.timestamp ??
      submittedAt ??
      filledAt ??
      pickTimestampString(
        raw['timestamp'],
        raw['time'],
        raw['updated_at'],
        raw['updatedAt'],
        raw['created_at'],
        raw['createdAt']
      );

    const normalizedSide = normalizeOrderText(side);
    const normalizedStatus = normalizeOrderText(status);
    const normalizedSymbol = symbol ? symbol.trim().toUpperCase() : null;

    if (!normalizedSide && !normalizedStatus && !normalizedSymbol && !quantity) {
      continue;
    }

    executions.push({
      id: orderId ?? entry.id,
      symbol: normalizedSymbol,
      side: normalizedSide,
      quantity: quantity,
      status: normalizedStatus,
      timestamp: timestamp,
      submittedAt,
      filledAt,
      message: entry.message
    });
  }

  return executions.slice(0, 10);
};

const buildKlinePhase = (
  key: string,
  record: Record<string, unknown> | null
): KlineRuntimePhaseViewModel => {
  const normalizedKey = key as keyof typeof KLINE_PHASE_LABELS;
  const title = KLINE_PHASE_LABELS[normalizedKey] ?? humanizeRuntimeMetricLabel(key);
  const phaseRecord = record ?? {};
  const statusRaw = pickString(
    phaseRecord.status,
    phaseRecord.state,
    phaseRecord.phase_status,
    phaseRecord.stage_status,
    phaseRecord.health
  );
  const status = statusRaw ? statusRaw.trim().toUpperCase() : null;

  const descriptorParts = new Set<string>();
  const descriptorCandidates = [
    pickString(phaseRecord.status_reason, phaseRecord.reason, phaseRecord.message, phaseRecord.description),
    pickString(phaseRecord.status_cause, phaseRecord.cause, phaseRecord.error, phaseRecord.error_detail),
    pickString(
      phaseRecord.status_cause_code,
      phaseRecord.code,
      phaseRecord.status_code,
      phaseRecord.error_code
    )
  ];
  descriptorCandidates.forEach((candidate) => {
    if (candidate) {
      descriptorParts.add(candidate);
    }
  });
  const statusDescriptor = descriptorParts.size ? Array.from(descriptorParts).join(' · ') : null;
  const statusTone = determinePhaseTone(status, statusDescriptor);
  const metrics = collectPhaseMetrics(phaseRecord);
  const logs = collectPhaseLogs(record);
  const orderExecutions = key === 'order_execution' ? collectOrderExecutions(record) : [];

  return {
    key,
    title,
    status,
    statusDescriptor,
    statusTone,
    metrics,
    logs,
    orderExecutions
  };
};

export const buildKlineRuntimeMetrics = (
  runtime: StrategyRuntimeDetail | null
): KlineRuntimeMetricsViewModel => {
  const snapshot = runtime?.snapshot ?? null;
  const summaryRecord = snapshot?.summary as Record<string, unknown> | null | undefined;
  const dataPushRecord = snapshot?.data_push as Record<string, unknown> | null | undefined;
  const subscriptionRecord = findPhaseRecord(snapshot, KLINE_PHASE_VARIANTS.subscription);
  const subscriptionMetrics = (subscriptionRecord?.metrics ?? null) as
    | Record<string, unknown>
    | null;
  const subscriptionSummary = (subscriptionRecord?.summary ?? null) as
    | Record<string, unknown>
    | null;
  const subscriptionCounts = (subscriptionRecord?.counts ?? null) as
    | Record<string, unknown>
    | null;

  const intervalValue = pickString(
    summaryRecord?.['interval'],
    summaryRecord?.['candle_interval'],
    dataPushRecord?.['interval'],
    dataPushRecord?.['subscription_interval'],
    subscriptionRecord?.['interval'],
    subscriptionRecord?.['subscription_interval'],
    subscriptionMetrics?.['interval'],
    subscriptionMetrics?.['subscription_interval'],
    subscriptionSummary?.['interval'],
    subscriptionCounts?.['interval']
  );

  const intervalLabel =
    pickString(
      summaryRecord?.['interval_label'],
      summaryRecord?.['interval_display'],
      dataPushRecord?.['interval_label'],
      dataPushRecord?.['interval_display'],
      subscriptionRecord?.['interval_label'],
      subscriptionRecord?.['interval_display'],
      subscriptionMetrics?.['interval_label'],
      subscriptionMetrics?.['interval_display'],
      subscriptionSummary?.['interval_label'],
      subscriptionCounts?.['interval_label']
    ) ?? intervalValue;

  return {
    interval: intervalValue,
    intervalLabel,
    phases: Object.keys(KLINE_PHASE_LABELS).map((phaseKey) =>
      buildKlinePhase(phaseKey, findPhaseRecord(snapshot, KLINE_PHASE_VARIANTS[phaseKey]))
    )
  };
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

const DEFAULT_DATA_LABEL = 'DOM';

const normalizeDataLabel = (label: string | null | undefined): string => {
  if (!label) {
    return DEFAULT_DATA_LABEL;
  }
  const trimmed = label.trim();
  return trimmed || DEFAULT_DATA_LABEL;
};

const formatAwaitingDataText = (label: string): string => `Awaiting ${label} data…`;

const formatAwaitingDataHintText = (label: string): string => `等待${label}数据…`;

const formatLastDataTimestampText = (label: string, timestamp: string): string =>
  `上次${label} ${timestamp}`;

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
  const label = normalizeDataLabel(metrics.dataLabel);
  if (metrics.awaitingData) {
    const awaitingText = formatAwaitingDataText(label);
    return descriptor ? `${awaitingText} (${descriptor})` : awaitingText;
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
    parts.push(formatAwaitingDataHintText(normalizeDataLabel(metrics.dataLabel)));
  } else {
    parts.push('未接收');
  }

  const descriptor = resolveReceivingDescriptor(metrics);
  if (descriptor && !metrics.awaitingData) {
    parts.push(descriptor);
  }

  if (metrics.dataPushSubscription) {
    parts.push(`订阅 ${metrics.dataPushSubscription}`);
  }

  if (metrics.dataPushSymbol) {
    parts.push(`标的 ${metrics.dataPushSymbol}`);
  }

  if (metrics.dataPushLastTimestamp) {
    parts.push(
      formatLastDataTimestampText(normalizeDataLabel(metrics.dataLabel), metrics.dataPushLastTimestamp)
    );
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

  const dataLabel = normalizeDataLabel(
    pickString(
      getSummaryValue('data_label'),
      getDataPushValue('data_label'),
      getSummaryValue('dataLabel'),
      getDataPushValue('dataLabel')
    )
  );

  return {
    isReceivingData,
    receivingReason,
    receivingCause,
    receivingCauseCode,
    dataLabel,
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

