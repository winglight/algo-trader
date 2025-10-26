import { resolveRequestUrl } from './config.js';

export interface MarketDataRangeEntryPayload {
  symbol?: string | null;
  data_type?: string | null;
  dataType?: string | null;
  start?: string | null;
  end?: string | null;
  path?: string | null;
  file_count?: number | string | null;
  fileCount?: number | string | null;
  total_size?: number | string | null;
  totalSize?: number | string | null;
  size_bytes?: number | string | null;
  sizeBytes?: number | string | null;
  volume?: number | string | null;
  records?: number | string | null;
  metadata?: Record<string, unknown> | null;
}

export interface MarketDataRangeResponsePayload {
  items?: MarketDataRangeEntryPayload[] | null;
  total?: number | null;
  last_refreshed?: string | null;
}

export interface MarketDataCoverageStats {
  start: string | null;
  end: string | null;
  fileCount: number;
  totalSize: number;
  totalVolume: number | null;
  recordCount: number | null;
  dataTypes: string[];
}

export interface MarketDataCoverageResult {
  symbol: string;
  bars: MarketDataCoverageStats | null;
  dom: MarketDataCoverageStats | null;
}

export class MarketDataAdminError extends Error {
  constructor(message: string, public readonly status?: number) {
    super(message);
    this.name = 'MarketDataAdminError';
  }
}

type NullableNumber = number | null;

type NullableString = string | null;

const FILE_COUNT_KEYS = ['file_count', 'fileCount', 'files', 'fileTotal', 'count'];
const SIZE_KEYS = ['total_size', 'totalSize', 'size_bytes', 'sizeBytes', 'bytes'];
const VOLUME_KEYS = ['volume', 'total_volume', 'volume_total', 'sum_volume'];
const RECORD_KEYS = ['record_count', 'recordCount', 'records', 'entries', 'bars'];
const START_KEYS = ['start', 'begin', 'from'];
const END_KEYS = ['end', 'finish', 'to'];
const PATH_KEYS = ['path', 'file_path', 'filePath', 'source_path', 'sourcePath'];
const ISO_TIMESTAMP_PATTERN =
  /\d{4}-\d{2}-\d{2}(?:[T_]\d{2}[:_-]?\d{2}(?:[:_-]?\d{2})?)?(?:Z|[+-]\d{2}:?\d{2})?/g;
const COMPACT_TIMESTAMP_PATTERN = /\d{8}T\d{6}(?:\d{2})?Z?/g;
const DIGIT_TIMESTAMP_PATTERN = /\d{8}(?:\d{2}(?:\d{2}(?:\d{2})?)?)?/g;

const toRecord = (value: unknown): Record<string, unknown> | null => {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    return null;
  }
  return value as Record<string, unknown>;
};

const normaliseNumber = (value: unknown): NullableNumber => {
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

const normalizeTimestamp = (value: unknown): NullableString => {
  if (typeof value !== 'string') {
    return null;
  }
  const trimmed = value.trim();
  if (!trimmed) {
    return null;
  }
  const parsed = Date.parse(trimmed);
  if (Number.isNaN(parsed)) {
    return trimmed;
  }
  return new Date(parsed).toISOString();
};

const compareTimestampValues = (left: string, right: string): number => {
  const leftParsed = Date.parse(left);
  const rightParsed = Date.parse(right);
  const leftValid = !Number.isNaN(leftParsed);
  const rightValid = !Number.isNaN(rightParsed);
  if (leftValid && rightValid) {
    if (leftParsed === rightParsed) {
      return 0;
    }
    return leftParsed < rightParsed ? -1 : 1;
  }
  if (leftValid) {
    return -1;
  }
  if (rightValid) {
    return 1;
  }
  return left.localeCompare(right);
};

const mergeStart = (current: NullableString, candidate: NullableString): NullableString => {
  if (!candidate) {
    return current;
  }
  if (!current) {
    return candidate;
  }
  return compareTimestampValues(candidate, current) < 0 ? candidate : current;
};

const mergeEnd = (current: NullableString, candidate: NullableString): NullableString => {
  if (!candidate) {
    return current;
  }
  if (!current) {
    return candidate;
  }
  return compareTimestampValues(candidate, current) > 0 ? candidate : current;
};

const sumNullable = (base: NullableNumber, value: NullableNumber): NullableNumber => {
  if (base == null) {
    return value ?? null;
  }
  if (value == null) {
    return base;
  }
  return base + value;
};

const collectFromSources = (sources: (Record<string, unknown> | null)[], keys: string[]): NullableNumber => {
  for (const source of sources) {
    if (!source) {
      continue;
    }
    for (const key of keys) {
      if (!(key in source)) {
        continue;
      }
      const candidate = normaliseNumber(source[key]);
      if (candidate != null) {
        return candidate;
      }
    }
  }
  return null;
};

const collectTimestampFromSources = (
  sources: (Record<string, unknown> | null)[],
  keys: string[]
): NullableString => {
  for (const source of sources) {
    if (!source) {
      continue;
    }
    for (const key of keys) {
      if (!(key in source)) {
        continue;
      }
      const candidate = normalizeTimestamp(source[key]);
      if (candidate) {
        return candidate;
      }
    }
  }
  return null;
};

const collectTimestampTokens = (value: string): string[] => {
  const ranges: { start: number; end: number; value: string }[] = [];
  const isoPattern = new RegExp(ISO_TIMESTAMP_PATTERN);
  let match: RegExpExecArray | null;
  while ((match = isoPattern.exec(value)) !== null) {
    ranges.push({ start: match.index, end: match.index + match[0].length, value: match[0] });
  }

  const compactPattern = new RegExp(COMPACT_TIMESTAMP_PATTERN);
  while ((match = compactPattern.exec(value)) !== null) {
    const start = match.index;
    const end = start + match[0].length;
    const overlapsIso = ranges.some((range) => start >= range.start && end <= range.end);
    if (overlapsIso) {
      continue;
    }
    ranges.push({ start, end, value: match[0] });
  }

  const digitPattern = new RegExp(DIGIT_TIMESTAMP_PATTERN);
  while ((match = digitPattern.exec(value)) !== null) {
    const start = match.index;
    const end = start + match[0].length;
    const overlapsExisting = ranges.some((range) => start >= range.start && end <= range.end);
    if (overlapsExisting) {
      continue;
    }
    ranges.push({ start, end, value: match[0] });
  }

  ranges.sort((a, b) => a.start - b.start);
  const seen = new Set<string>();
  const tokens: string[] = [];
  for (const range of ranges) {
    const token = range.value.trim();
    if (!token) {
      continue;
    }
    const key = `${range.start}:${token}`;
    if (seen.has(key)) {
      continue;
    }
    seen.add(key);
    tokens.push(token);
  }
  return tokens;
};

const createUtcDate = (
  year: number,
  month: number,
  day: number,
  hour = 0,
  minute = 0,
  second = 0
): Date => new Date(Date.UTC(year, month - 1, day, hour, minute, second));

const parseTimestampToken = (token: string): NullableString => {
  const trimmed = token.trim();
  if (!trimmed) {
    return null;
  }

  const parsed = Date.parse(trimmed);
  if (!Number.isNaN(parsed)) {
    return new Date(parsed).toISOString();
  }

  const digitsOnly = trimmed.replace(/[^0-9]/g, '');
  if (/^\d{14}$/.test(digitsOnly)) {
    const year = Number.parseInt(digitsOnly.slice(0, 4), 10);
    const month = Number.parseInt(digitsOnly.slice(4, 6), 10);
    const day = Number.parseInt(digitsOnly.slice(6, 8), 10);
    const hour = Number.parseInt(digitsOnly.slice(8, 10), 10);
    const minute = Number.parseInt(digitsOnly.slice(10, 12), 10);
    const second = Number.parseInt(digitsOnly.slice(12, 14), 10);
    return createUtcDate(year, month, day, hour, minute, second).toISOString();
  }

  if (/^\d{12}$/.test(digitsOnly)) {
    const year = Number.parseInt(digitsOnly.slice(0, 4), 10);
    const month = Number.parseInt(digitsOnly.slice(4, 6), 10);
    const day = Number.parseInt(digitsOnly.slice(6, 8), 10);
    const hour = Number.parseInt(digitsOnly.slice(8, 10), 10);
    const minute = Number.parseInt(digitsOnly.slice(10, 12), 10);
    return createUtcDate(year, month, day, hour, minute, 0).toISOString();
  }

  if (/^\d{8}$/.test(digitsOnly)) {
    const year = Number.parseInt(digitsOnly.slice(0, 4), 10);
    const month = Number.parseInt(digitsOnly.slice(4, 6), 10);
    const day = Number.parseInt(digitsOnly.slice(6, 8), 10);
    return createUtcDate(year, month, day).toISOString();
  }

  if (/^\d{4}-\d{2}-\d{2}$/.test(trimmed)) {
    const [year, month, day] = trimmed.split('-').map((part) => Number.parseInt(part, 10));
    if (Number.isFinite(year) && Number.isFinite(month) && Number.isFinite(day)) {
      return createUtcDate(year, month, day).toISOString();
    }
  }

  return null;
};

const extractTimestampsFromPath = (value: unknown): { start: NullableString; end: NullableString } => {
  if (typeof value !== 'string') {
    return { start: null, end: null };
  }
  const withoutExtension = value.replace(/\.[^./\\]+$/, '');
  const tokens = collectTimestampTokens(withoutExtension);
  const timestamps: string[] = [];
  for (const token of tokens) {
    const parsed = parseTimestampToken(token);
    if (parsed) {
      timestamps.push(parsed);
      if (timestamps.length === 2) {
        break;
      }
    }
  }

  if (timestamps.length === 0) {
    return { start: null, end: null };
  }
  if (timestamps.length === 1) {
    return { start: timestamps[0], end: timestamps[0] };
  }
  return { start: timestamps[0], end: timestamps[1] };
};

const maybeString = (value: unknown): string | null => {
  if (typeof value !== 'string') {
    return null;
  }
  const trimmed = value.trim();
  return trimmed ? trimmed : null;
};

const collectPathCandidates = (
  entry: MarketDataRangeEntryPayload,
  sources: (Record<string, unknown> | null)[]
): string[] => {
  const candidates: string[] = [];
  const entryPath = maybeString(entry.path ?? null);
  if (entryPath) {
    candidates.push(entryPath);
  }
  for (const source of sources) {
    if (!source) {
      continue;
    }
    for (const key of PATH_KEYS) {
      const candidate = maybeString(source[key]);
      if (candidate) {
        candidates.push(candidate);
      }
    }
  }
  return candidates;
};

const normaliseDataType = (value: string | null | undefined): string => {
  if (!value) {
    return '';
  }
  return value.trim().toLowerCase();
};

const isBarDataType = (value: string): boolean => {
  if (!value) {
    return false;
  }
  if (value.startsWith('bar')) {
    return true;
  }
  if (/^\d+[smhdw]$/.test(value)) {
    return true;
  }
  if (value.includes('kline')) {
    return true;
  }
  return false;
};

const isDomDataType = (value: string): boolean => {
  if (!value) {
    return false;
  }
  if (value === 'dom') {
    return true;
  }
  return value.includes('dom') || value.includes('depth');
};

const createEmptyStats = (): MarketDataCoverageStats => ({
  start: null,
  end: null,
  fileCount: 0,
  totalSize: 0,
  totalVolume: null,
  recordCount: null,
  dataTypes: []
});

const collectStatsFromEntry = (
  stats: MarketDataCoverageStats,
  entry: MarketDataRangeEntryPayload,
  normalizedType: string
) => {
  if (!stats.dataTypes.includes(normalizedType)) {
    stats.dataTypes.push(normalizedType);
  }

  const metadata = toRecord(entry.metadata ?? null);
  const nestedSources = [metadata, toRecord(metadata?.stats ?? null), toRecord(metadata?.summary ?? null)];

  let start =
    normalizeTimestamp(entry.start ?? null) ??
    collectTimestampFromSources(nestedSources, START_KEYS) ??
    collectTimestampFromSources([metadata], START_KEYS);
  let end =
    normalizeTimestamp(entry.end ?? null) ??
    collectTimestampFromSources(nestedSources, END_KEYS) ??
    collectTimestampFromSources([metadata], END_KEYS);

  if (!start || !end) {
    const pathCandidates = collectPathCandidates(entry, [metadata, ...nestedSources]);
    for (const candidate of pathCandidates) {
      const { start: candidateStart, end: candidateEnd } = extractTimestampsFromPath(candidate);
      if (!start && candidateStart) {
        start = candidateStart;
      }
      if (!end && candidateEnd) {
        end = candidateEnd;
      }
      if (start && end) {
        break;
      }
    }
  }

  stats.start = mergeStart(stats.start, start);
  stats.end = mergeEnd(stats.end, end);

  const fileCountValue =
    normaliseNumber(entry.file_count ?? entry.fileCount ?? null) ??
    collectFromSources([...nestedSources, metadata], FILE_COUNT_KEYS);
  const fileCount = fileCountValue != null ? fileCountValue : 1;
  const totalSize =
    normaliseNumber(entry.total_size ?? entry.totalSize ?? entry.size_bytes ?? entry.sizeBytes ?? null) ??
    collectFromSources([...nestedSources, metadata], SIZE_KEYS) ??
    0;
  const totalVolume =
    normaliseNumber(entry.volume ?? null) ??
    collectFromSources([...nestedSources, metadata], VOLUME_KEYS);
  const recordCount =
    normaliseNumber(entry.records ?? null) ?? collectFromSources([...nestedSources, metadata], RECORD_KEYS);

  stats.fileCount += fileCount;
  stats.totalSize += totalSize;
  stats.totalVolume = sumNullable(stats.totalVolume, totalVolume);
  stats.recordCount = sumNullable(stats.recordCount, recordCount);
};

const aggregateCoverageBySymbol = (
  entries: MarketDataRangeEntryPayload[],
  symbol: string
): MarketDataCoverageResult => {
  const normalizedSymbol = symbol.trim().toUpperCase();
  const barStats = createEmptyStats();
  const domStats = createEmptyStats();

  for (const entry of entries) {
    const entrySymbol = (entry.symbol ?? '').trim();
    if (!entrySymbol) {
      continue;
    }
    if (entrySymbol.toUpperCase() !== normalizedSymbol) {
      continue;
    }
    const rawType = normaliseDataType(entry.data_type ?? entry.dataType ?? null);
    if (!rawType) {
      continue;
    }
    if (isBarDataType(rawType)) {
      collectStatsFromEntry(barStats, entry, rawType);
    } else if (isDomDataType(rawType)) {
      collectStatsFromEntry(domStats, entry, rawType);
    }
  }

  const bars = barStats.dataTypes.length ? barStats : null;
  const dom = domStats.dataTypes.length ? domStats : null;

  return {
    symbol,
    bars,
    dom
  };
};

const fetchJson = async <T>(path: string, token: string, init?: RequestInit): Promise<T> => {
  const headers: HeadersInit = {
    Accept: 'application/json',
    ...(init?.headers ?? {}),
    Authorization: `Bearer ${token}`
  };
  if (init?.body && !(headers as Record<string, string>)['Content-Type']) {
    (headers as Record<string, string>)['Content-Type'] = 'application/json';
  }

  const response = await fetch(resolveRequestUrl(path), {
    ...init,
    headers
  });

  if (response.status === 401) {
    throw new MarketDataAdminError('认证已失效，请重新登录', response.status);
  }

  if (!response.ok) {
    let detail = '请求行情数据管理接口失败';
    try {
      const payload = await response.json();
      if (payload && typeof payload === 'object') {
        const message = (payload as { detail?: string; message?: string }).detail ?? (payload as { message?: string }).message;
        if (typeof message === 'string' && message.trim()) {
          detail = message;
        }
      }
    } catch (error) {
      // ignore parsing error and use default detail
    }
    throw new MarketDataAdminError(detail, response.status);
  }

  if (response.status === 204) {
    return {} as T;
  }

  const text = await response.text();
  if (!text) {
    return {} as T;
  }

  try {
    return JSON.parse(text) as T;
  } catch (error) {
    throw new MarketDataAdminError('解析行情数据管理响应失败', response.status);
  }
};

export const fetchMarketDataRangesBySymbol = async (
  token: string,
  params: { symbol: string; refresh?: boolean }
): Promise<MarketDataCoverageResult> => {
  const searchParams = new URLSearchParams();
  searchParams.set('symbol', params.symbol);
  if (params.refresh) {
    searchParams.set('refresh', 'true');
  }
  const query = searchParams.toString();
  const endpoint = query ? `/data/market/ranges?${query}` : '/data/market/ranges';
  const payload = await fetchJson<MarketDataRangeResponsePayload>(endpoint, token, { method: 'GET' });
  const items = Array.isArray(payload.items) ? payload.items : [];
  return aggregateCoverageBySymbol(items, params.symbol);
};

export const requestHistoricalBackfill = async (
  token: string,
  params: { symbol: string; secType?: string | null; timeframe?: string | null; durationYears?: number | null }
): Promise<Record<string, unknown>> => {
  const body: Record<string, unknown> = { symbol: params.symbol };
  if (params.secType) {
    body.sec_type = params.secType;
  }
  body.timeframe = params.timeframe ?? 'bar_1m';
  if (params.durationYears && Number.isFinite(params.durationYears) && params.durationYears > 0) {
    body.duration_years = Math.floor(params.durationYears);
  }
  return fetchJson<Record<string, unknown>>('/data/market/backfill/history', token, {
    method: 'POST',
    body: JSON.stringify(body)
  });
};

export const __TESTING__ = {
  normaliseDataType,
  isBarDataType,
  isDomDataType,
  aggregateCoverageBySymbol,
  collectStatsFromEntry,
  compareTimestampValues
};
