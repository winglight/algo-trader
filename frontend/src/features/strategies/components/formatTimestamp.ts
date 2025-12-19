import { formatWithTimezone, getBrowserResolvedTimeZone, normalizeTimestampToUtc } from '@utils/timezone';

const TIMESTAMP_FORMAT: Intl.DateTimeFormatOptions = {
  year: 'numeric',
  month: '2-digit',
  day: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
  second: '2-digit',
  hour12: false
};

export const formatTimestamp = (
  value: string | null | undefined,
  options?: { timezone?: string | null; locale?: string | string[] }
): string => {
  if (!value) {
    return '—';
  }

  const normalized = normalizeTimestampToUtc(value) ?? value;
  const locale = options?.locale ?? 'zh-CN';
  const preferredTimeZoneCandidate =
    typeof options?.timezone === 'string' && options.timezone.trim().length > 0
      ? options.timezone.trim()
      : getBrowserResolvedTimeZone();
  const preferredTimeZone =
    typeof preferredTimeZoneCandidate === 'string' && preferredTimeZoneCandidate.trim().length > 0
      ? preferredTimeZoneCandidate.trim()
      : null;

  const formatted = formatWithTimezone(
    normalized,
    TIMESTAMP_FORMAT,
    locale,
    preferredTimeZone ?? null
  );

  if (formatted) {
    return formatted.replace(/\u202f/g, ' ');
  }

  try {
    const date = new Date(normalized);
    if (!Number.isNaN(date.getTime())) {
      return date.toLocaleString(locale, { ...TIMESTAMP_FORMAT, timeZone: preferredTimeZone ?? undefined });
    }
  } catch (error) {
    // Ignore parsing fallback errors and return the original value below.
  }

  return value;
};
