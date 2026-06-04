const HAS_TIMEZONE_SUFFIX = /(?:z|[+-]\d{2}:?\d{2})$/i;
const DATE_ONLY = /^\d{4}-\d{2}-\d{2}$/;

export const parseUtcTimestamp = (value?: string | number | null): Date | null => {
  if (value == null || value === '') {
    return null;
  }
  if (typeof value === 'number') {
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? null : date;
  }
  const raw = String(value).trim();
  if (!raw) {
    return null;
  }
  const normalized = DATE_ONLY.test(raw) || HAS_TIMEZONE_SUFFIX.test(raw)
    ? raw
    : `${raw.replace(' ', 'T')}Z`;
  const date = new Date(normalized);
  return Number.isNaN(date.getTime()) ? null : date;
};

export const formatBrowserDateTime = (value?: string | number | null, empty = '-'): string => {
  if (value == null || value === '') {
    return empty;
  }
  const date = parseUtcTimestamp(value);
  return date ? date.toLocaleString() : String(value);
};

export const formatBrowserLocalDateTime = (value?: string | number | null, empty = '-'): string => {
  if (value == null || value === '') {
    return empty;
  }
  const date = parseUtcTimestamp(value);
  if (!date) {
    return String(value);
  }
  return date.toLocaleString(undefined, {
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit'
  });
};

export const formatBrowserCompactTime = (value?: string | number | null, empty = '-'): string => {
  if (value == null || value === '') {
    return empty;
  }
  const date = parseUtcTimestamp(value);
  if (!date) {
    return String(value);
  }
  return `${date.getMonth() + 1}/${date.getDate()} ${String(date.getHours()).padStart(2, '0')}:${String(date.getMinutes()).padStart(2, '0')}`;
};

export const formatBrowserCompactDate = (value?: string | number | null, empty = '-'): string => {
  if (value == null || value === '') {
    return empty;
  }
  const date = parseUtcTimestamp(value);
  if (!date) {
    return String(value);
  }
  return `${date.getMonth() + 1}/${date.getDate()}`;
};
