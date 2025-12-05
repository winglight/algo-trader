import type { SymbolInfo, TimeframeOption } from '@features/dashboard/types';
import { resolveTickSize } from '@features/dashboard/utils/priceFormatting';
import { resolveRequestUrl } from './config.js';

export interface MarketCatalogEntryPayload {
  symbol?: string;
  data_type?: string;
  start?: string | null;
  end?: string | null;
  path?: string;
  size_bytes?: number;
  updated_at?: string;
  metadata?: Record<string, unknown> | null;
  sec_type?: string | null;
  secType?: string | null;
  exchange?: string | null;
  exchange_code?: string | null;
  exchangeCode?: string | null;
  tick_size?: number | string | null;
  tickSize?: number | string | null;
  dom?: unknown;
  depth?: unknown;
  enable_dom?: unknown;
  has_dom?: unknown;
  supports_dom?: unknown;
}

export interface MarketCatalogListResponse {
  items?: MarketCatalogEntryPayload[] | null;
  total?: number | null;
  last_refreshed?: string | null;
  preferred_symbol?: string | null;
}

export interface MarketDirectoryResult {
  symbols: SymbolInfo[];
  timeframes: TimeframeOption[];
  lastRefreshed?: string | null;
  preferredSymbol?: string | null;
}

export class MarketDirectoryError extends Error {
  constructor(message: string, public readonly status?: number) {
    super(message);
    this.name = 'MarketDirectoryError';
  }
}

type RequestJsonMethod = 'GET' | 'POST';

interface RequestJsonOptions {
  method?: RequestJsonMethod;
  failureMessage: string;
  timeoutMs?: number;
  timeoutMessage?: string;
}

const requestJson = async <T>(path: string, token: string, options: RequestJsonOptions): Promise<T> => {
  const { method = 'GET', failureMessage, timeoutMs, timeoutMessage } = options;
  const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
  const timer = typeof timeoutMs === 'number' && timeoutMs > 0 && controller ? setTimeout(() => controller.abort(), timeoutMs) : null;
  let response: Response;
  try {
    response = await fetch(resolveRequestUrl(path), {
      method,
      headers: {
        Accept: 'application/json',
        Authorization: `Bearer ${token}`
      },
      signal: controller?.signal
    });
  } catch (error) {
    if (timer) clearTimeout(timer);
    const message = timeoutMessage || failureMessage;
    throw new MarketDirectoryError(message, 408);
  }
  if (timer) clearTimeout(timer);

  if (response.status === 401) {
    throw new MarketDirectoryError('认证状态已失效，请重新登录', response.status);
  }
  if (!response.ok) {
    throw new MarketDirectoryError(failureMessage, response.status);
  }

  try {
    return (await response.json()) as T;
  } catch (error) {
    throw new MarketDirectoryError('解析行情目录响应失败', response.status);
  }
};

const timeframeLabels: Record<string, string> = {
  '1s': '1秒',
  '5s': '5秒',
  '10s': '10秒',
  '15s': '15秒',
  '30s': '30秒',
  '1m': '1分',
  '3m': '3分',
  '5m': '5分',
  '15m': '15分',
  '30m': '30分',
  '1h': '1小时',
  '4h': '4小时',
  '1d': '日线',
  '1w': '周线'
};

const normaliseTimeframeValue = (value: string | null | undefined): string | null => {
  if (!value) {
    return null;
  }
  const trimmed = value.trim();
  if (!trimmed) {
    return null;
  }
  const match = /^(?:bar_)?(\d+)([smhdw])$/i.exec(trimmed);
  if (!match) {
    return null;
  }
  const [, magnitude, unit] = match;
  return `${magnitude}${unit.toLowerCase()}`;
};

const timeframeLikePattern = /^(?:bar_)?\d+[smhdw]$/i;

const hasAlphabeticCharacter = (value: string): boolean => /[A-Za-z]/.test(value);

const toRecord = (value: unknown): Record<string, unknown> | null => {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    return null;
  }
  return value as Record<string, unknown>;
};

const normaliseSymbolValue = (value: string | null | undefined): string | null => {
  if (!value) {
    return null;
  }
  const trimmed = value.trim();
  if (!trimmed) {
    return null;
  }
  const withoutPrefix = trimmed.replace(/^symbol[:=]/i, '');
  if (
    timeframeLikePattern.test(withoutPrefix) ||
    withoutPrefix.toLowerCase() === 'bars' ||
    withoutPrefix.includes('=') ||
    !hasAlphabeticCharacter(withoutPrefix)
  ) {
    return null;
  }
  return withoutPrefix;
};

const splitPathSegments = (value: string): string[] =>
  value
    .replace(/\\+/g, '/')
    .split('/')
    .map((segment) => segment.trim())
    .filter((segment) => Boolean(segment));

const extractKeyFromPath = (path: string | null | undefined, key: string): string | null => {
  if (!path) {
    return null;
  }
  const normalizedKey = key.trim().toLowerCase();
  const segments = splitPathSegments(path);
  for (const segment of segments) {
    const match = /^([A-Za-z0-9_-]+)[:=](.+)$/.exec(segment);
    if (!match) {
      continue;
    }
    const [, rawKey, rawValue] = match;
    if (rawKey && rawKey.trim().toLowerCase() === normalizedKey) {
      return rawValue ?? null;
    }
  }
  return null;
};

const extractSymbolFromPath = (path: string | null | undefined): string | null => {
  if (!path) {
    return null;
  }
  const segments = splitPathSegments(path);
  for (let i = segments.length - 1; i >= 0; i -= 1) {
    const segment = segments[i];
    if (!segment || segment.includes('.')) {
      continue;
    }
    const match = /symbol[:=]([^/]+)/i.exec(segment);
    if (match && match[1]) {
      const candidate = normaliseSymbolValue(match[1]);
      if (candidate) {
        return candidate;
      }
      continue;
    }
    if (segment.toLowerCase() === 'symbol' && i + 1 < segments.length) {
      const candidate = normaliseSymbolValue(segments[i + 1]);
      if (candidate) {
        return candidate;
      }
      continue;
    }
    const candidate = normaliseSymbolValue(segment);
    if (candidate) {
      return candidate;
    }
  }
  return null;
};

const extractTimeframeFromPath = (path: string | null | undefined): string | null => {
  if (!path) {
    return null;
  }
  const segments = splitPathSegments(path);
  for (const segment of segments) {
    if (timeframeLikePattern.test(segment)) {
      const normalised = normaliseTimeframeValue(segment);
      if (normalised) {
        return normalised;
      }
    }
  }
  return null;
};

const findValueByKey = (
  source: unknown,
  matcher: (key: string) => boolean,
  visited = new Set<unknown>()
): unknown => {
  if (!source || typeof source !== 'object' || visited.has(source)) {
    return null;
  }
  visited.add(source);
  const record = source as Record<string, unknown>;
  for (const [key, value] of Object.entries(record)) {
    const normalizedKey = key.trim().toLowerCase();
    if (matcher(normalizedKey)) {
      return value;
    }
    if (value && typeof value === 'object') {
      const nested = findValueByKey(value, matcher, visited);
      if (nested !== null && nested !== undefined) {
        return nested;
      }
    }
  }
  return null;
};

const parseNumber = (value: unknown): number | null => {
  if (typeof value === 'number') {
    return Number.isFinite(value) ? value : null;
  }
  if (typeof value === 'string') {
    const trimmed = value.trim();
    if (!trimmed) {
      return null;
    }
    const numeric = Number(trimmed);
    return Number.isFinite(numeric) ? numeric : null;
  }
  return null;
};

const normalizeSecType = (value: unknown): string | null => {
  if (typeof value === 'string') {
    const trimmed = value.trim();
    return trimmed ? trimmed.toUpperCase() : null;
  }
  return null;
};

const normalizeExchange = (value: unknown): string | null => {
  if (typeof value === 'string') {
    const trimmed = value.trim();
    return trimmed ? trimmed.toUpperCase() : null;
  }
  return null;
};

const parseBooleanFlag = (value: unknown): boolean | null => {
  if (typeof value === 'boolean') {
    return value;
  }
  if (typeof value === 'number') {
    if (!Number.isFinite(value)) {
      return null;
    }
    if (value === 0) {
      return false;
    }
    if (value === 1) {
      return true;
    }
    return value > 0;
  }
  if (typeof value === 'string') {
    const normalized = value.trim().toLowerCase();
    if (!normalized) {
      return null;
    }
    if (['true', '1', 'yes', 'y', 'enabled', 'on', '支持', '可用'].includes(normalized)) {
      return true;
    }
    if (['false', '0', 'no', 'n', 'disabled', 'off', 'unsupported', '否', '不可用'].includes(normalized)) {
      return false;
    }
  }
  if (Array.isArray(value)) {
    let hasFalse = false;
    for (const entry of value) {
      const parsed = parseBooleanFlag(entry);
      if (parsed === true) {
        return true;
      }
      if (parsed === false) {
        hasFalse = true;
      }
    }
    return hasFalse ? false : null;
  }
  if (value && typeof value === 'object') {
    const record = value as Record<string, unknown>;
    let hasFalse = false;
    for (const nested of Object.values(record)) {
      const parsed = parseBooleanFlag(nested);
      if (parsed === true) {
        return true;
      }
      if (parsed === false) {
        hasFalse = true;
      }
    }
    return hasFalse ? false : null;
  }
  return null;
};

const resolveDomCapability = (
  current: boolean | null | undefined,
  next: boolean | null | undefined
): boolean | null => {
  if (next === true) {
    return true;
  }
  if (next === false) {
    if (current === true) {
      return true;
    }
    return false;
  }
  return current ?? null;
};

const collectSymbolMetadata = (
  entry: MarketCatalogEntryPayload
): { tickSize?: number | null; secType?: string | null; exchange?: string | null; domCapable?: boolean | null } => {
  const metadataRecord = toRecord(entry.metadata);
  const secTypeCandidate =
    normalizeSecType(
      entry.sec_type ??
        entry.secType ??
        findValueByKey(metadataRecord, (key) => key === 'sec_type' || key === 'sectype') ??
        extractKeyFromPath(entry.path, 'sec_type')
    ) ?? null;
  const exchangeCandidate =
    normalizeExchange(
      entry.exchange ??
        entry.exchange_code ??
        entry.exchangeCode ??
        findValueByKey(
          metadataRecord,
          (key) => key === 'exchange' || key === 'primary_exchange' || key === 'listed_exchange' || key === 'exchange_code'
        ) ??
        extractKeyFromPath(entry.path, 'exchange')
    ) ?? null;
  const tickSizeCandidate =
    parseNumber(entry.tick_size ?? entry.tickSize) ??
    parseNumber(findValueByKey(metadataRecord, (key) => key === 'tick_size' || key === 'ticksize')) ??
    parseNumber(extractKeyFromPath(entry.path, 'tick_size')) ??
    null;
  const domFlagCandidate =
    parseBooleanFlag(
      entry.dom ??
        entry.depth ??
        entry.enable_dom ??
        entry.has_dom ??
        entry.supports_dom ??
        findValueByKey(
          metadataRecord,
          (key) =>
            key === 'dom' ||
            key === 'depth' ||
            key === 'enable_dom' ||
            key === 'has_dom' ||
            key === 'supports_dom' ||
            key === 'dom_capable'
        ) ??
        extractKeyFromPath(entry.path, 'dom')
    );

  return {
    tickSize: tickSizeCandidate ?? null,
    secType: secTypeCandidate,
    exchange: exchangeCandidate,
    domCapable: domFlagCandidate ?? null
  };
};

const inferDomFromSecType = (secType: string | null | undefined): boolean | null => {
  if (!secType) {
    return null;
  }
  const normalized = secType.trim().toUpperCase();
  if (!normalized) {
    return null;
  }
  if (['STK', 'ETF', 'CFD'].includes(normalized)) {
    return false;
  }
  if (['FUT', 'FOP', 'FUTOPT', 'FWD', 'CMDTY'].includes(normalized)) {
    return true;
  }
  return null;
};

const toSymbolInfo = (symbol: string): SymbolInfo => ({
  symbol,
  description: symbol,
  exchange: '—',
  tickSize: resolveTickSize(symbol),
  secType: null,
  domCapable: null
});

const toTimeframeOption = (value: string): TimeframeOption => ({
  value,
  label: timeframeLabels[value] ?? value
});

const toMarketDirectoryResult = (payload: MarketCatalogListResponse): MarketDirectoryResult => {
  const entries = Array.isArray(payload.items) ? payload.items : [];
  const preferredSymbol = normaliseSymbolValue(payload.preferred_symbol) ?? null;

  const symbolMap = new Map<string, SymbolInfo>();
  const timeframeSet = new Set<string>();
  for (const entry of entries) {
    const symbolValue = normaliseSymbolValue(entry.symbol) ?? extractSymbolFromPath(entry.path);
    if (symbolValue) {
      const normalizedKey = symbolValue.toUpperCase();
      const existing = symbolMap.get(normalizedKey);
      const baseInfo = existing ?? toSymbolInfo(symbolValue);
      if (!existing) {
        baseInfo.symbol = symbolValue;
        baseInfo.description = symbolValue;
        symbolMap.set(normalizedKey, baseInfo);
      }
      const metadata = collectSymbolMetadata(entry);
      if (metadata.tickSize != null) {
        baseInfo.tickSize = metadata.tickSize;
      }
      if (metadata.exchange) {
        baseInfo.exchange = metadata.exchange;
      }
      if (metadata.secType) {
        baseInfo.secType = metadata.secType;
      }
      baseInfo.domCapable = resolveDomCapability(baseInfo.domCapable, metadata.domCapable);
    }
    const timeframeValue =
      normaliseTimeframeValue(entry.data_type) ?? extractTimeframeFromPath(entry.path);
    if (timeframeValue) {
      timeframeSet.add(timeframeValue);
    }
  }

  if (preferredSymbol) {
    const normalizedKey = preferredSymbol.toUpperCase();
    if (!symbolMap.has(normalizedKey)) {
      symbolMap.set(normalizedKey, toSymbolInfo(preferredSymbol));
    }
  }

  const symbols = Array.from(symbolMap.values())
    .map((info) => {
      const secType = info.secType ?? null;
      const inferredDom = inferDomFromSecType(secType);
      return {
        ...info,
        tickSize: info.tickSize ?? resolveTickSize(info.symbol),
        exchange: info.exchange && info.exchange.trim() ? info.exchange : '—',
        secType,
        domCapable: resolveDomCapability(info.domCapable, inferredDom)
      };
    })
    .sort((a, b) => a.symbol.localeCompare(b.symbol));
  const timeframes = Array.from(timeframeSet)
    .sort((a, b) => a.localeCompare(b))
    .map(toTimeframeOption);

  return {
    symbols,
    timeframes,
    lastRefreshed: payload.last_refreshed ?? null,
    preferredSymbol
  };
};

export const fetchMarketDirectory = async (token: string): Promise<MarketDirectoryResult> => {
  const payload = await requestJson<MarketCatalogListResponse>('/data/market/ranges', token, {
    failureMessage: '获取行情目录失败',
    timeoutMs: 4000,
    timeoutMessage: '获取行情目录超时'
  });
  return toMarketDirectoryResult(payload);
};

export const refreshMarketDirectory = async (token: string): Promise<MarketDirectoryResult> => {
  const payload = await requestJson<MarketCatalogListResponse>('/data/market/catalog/refresh', token, {
    method: 'POST',
    failureMessage: '刷新行情目录失败'
  });
  return toMarketDirectoryResult(payload);
};

export const __TESTING__ = {
  normaliseSymbolValue,
  extractSymbolFromPath
};
