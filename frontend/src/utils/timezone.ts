const ISO_TIMEZONE_SUFFIX = /(Z|z|[+-]\d{2}:?\d{2})$/;

const resolveBrowserTimeZone = (): string | null => {
  if (typeof Intl === 'undefined' || typeof Intl.DateTimeFormat !== 'function') {
    return null;
  }

  try {
    const { timeZone } = Intl.DateTimeFormat().resolvedOptions();
    if (typeof timeZone === 'string' && timeZone.trim()) {
      return timeZone;
    }
  } catch (error) {
    if (!(error instanceof RangeError)) {
      throw error;
    }
  }

  return null;
};

const detectedTimeZone = resolveBrowserTimeZone();

export const DEFAULT_MARKET_TIMEZONE = detectedTimeZone ?? null;

let runtimeResolvedTimeZone: string | null | undefined;

export const getBrowserResolvedTimeZone = (): string | null => {
  if (runtimeResolvedTimeZone !== undefined) {
    return runtimeResolvedTimeZone;
  }

  const resolved = resolveBrowserTimeZone();
  if (resolved) {
    runtimeResolvedTimeZone = resolved;
    return runtimeResolvedTimeZone;
  }

  runtimeResolvedTimeZone = DEFAULT_MARKET_TIMEZONE ?? null;
  return runtimeResolvedTimeZone;
};

const ensureTimePortion = (value: string): string => {
  if (value.includes('T')) {
    return value;
  }
  if (value.includes(' ')) {
    const [datePart, timePart] = value.split(' ');
    if (timePart) {
      return `${datePart}T${timePart}`;
    }
  }
  return `${value}T00:00:00`;
};

const sanitizeFractionalSeconds = (value: string): string => {
  if (!value.includes('.')) {
    return value;
  }
  return value.replace(/(\.\d{3})\d+(?=(?:Z|z|[+-]\d{2}:?\d{2})?$)/, '$1');
};

const buildCandidates = (value: string): string[] => {
  const base = ensureTimePortion(value.replace(/\s+/g, ' ').trim().replace(' ', 'T'));
  if (!base) {
    return [];
  }
  const candidates = new Set<string>();
  const hasTimezone = ISO_TIMEZONE_SUFFIX.test(base);
  if (hasTimezone) {
    candidates.add(base);
  } else {
    candidates.add(`${base}Z`);
    candidates.add(`${base}+00:00`);
  }
  candidates.add(base);
  return Array.from(candidates);
};

export const normalizeTimestampToUtc = (value: string | null | undefined): string | null => {
  if (typeof value !== 'string') {
    return null;
  }
  const trimmed = value.trim();
  if (!trimmed) {
    return null;
  }
  const candidates = buildCandidates(trimmed);
  for (const candidate of candidates) {
    const parsed = Date.parse(sanitizeFractionalSeconds(candidate));
    if (!Number.isNaN(parsed)) {
      return new Date(parsed).toISOString();
    }
  }
  return null;
};

export const formatWithTimezone = (
  value: string | number | Date | null | undefined,
  options: Intl.DateTimeFormatOptions,
  locale: string | string[] = 'zh-CN',
  preferredTimeZone: string | null = null
): string | null => {
  if (value === null || value === undefined) {
    return null;
  }

  const date = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(date.getTime())) {
    return null;
  }

  const buildFormatter = (timeZone?: string) =>
    new Intl.DateTimeFormat(locale, timeZone ? { ...options, timeZone } : options);

  const tried = new Set<string>();
  const timeZonesToTry = [
    preferredTimeZone,
    getBrowserResolvedTimeZone(),
    DEFAULT_MARKET_TIMEZONE
  ].filter((tz): tz is string => typeof tz === 'string' && tz.trim().length > 0);

  for (const timeZone of timeZonesToTry) {
    if (tried.has(timeZone)) {
      continue;
    }
    tried.add(timeZone);
    try {
      return buildFormatter(timeZone).format(date);
    } catch (error) {
      if (!(error instanceof RangeError)) {
        throw error;
      }
    }
  }

  return buildFormatter().format(date);
};

export const __timezoneTestUtils = {
  resetRuntimeTimeZoneCache: () => {
    runtimeResolvedTimeZone = undefined;
  }
};

