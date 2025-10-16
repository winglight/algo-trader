const assert = (condition: unknown, message: string): void => {
  if (!condition) {
    throw new Error(message);
  }
};

const buildFormatter = (
  options: Intl.DateTimeFormatOptions,
  locale: string,
  timeZone?: string
): Intl.DateTimeFormat => {
  if (timeZone) {
    return new Intl.DateTimeFormat(locale, { ...options, timeZone });
  }
  return new Intl.DateTimeFormat(locale, options);
};

import { formatWithTimezone, normalizeTimestampToUtc } from './timezone.js';

const SAMPLE_ISO = '2024-06-15T12:34:56Z';
const OPTIONS: Intl.DateTimeFormatOptions = {
  year: 'numeric',
  month: '2-digit',
  day: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
  hour12: false
};
const LOCALE = 'en-US';

const utcExpected = buildFormatter(OPTIONS, LOCALE, 'UTC').format(new Date(SAMPLE_ISO));
const utcActual = formatWithTimezone(SAMPLE_ISO, OPTIONS, LOCALE, 'UTC');
assert(utcActual === utcExpected, 'formatWithTimezone should honor provided timezone');

const localExpected = buildFormatter(OPTIONS, LOCALE).format(new Date(SAMPLE_ISO));
const localActual = formatWithTimezone(SAMPLE_ISO, OPTIONS, LOCALE, null);
assert(localActual === localExpected, 'formatWithTimezone should support browser default when timezone omitted');

const invalidTimezoneResult = formatWithTimezone(SAMPLE_ISO, OPTIONS, LOCALE, 'Invalid/Timezone');
assert(
  invalidTimezoneResult === localExpected,
  'formatWithTimezone should fall back to browser default when timezone is invalid'
);

const invalidDateResult = formatWithTimezone('not-a-date', OPTIONS, LOCALE, 'UTC');
assert(invalidDateResult === null, 'formatWithTimezone should return null for invalid date inputs');

const normalizedUtc = normalizeTimestampToUtc('2024-06-15T20:34:56+08:00');
assert(
  normalizedUtc === '2024-06-15T12:34:56.000Z',
  'normalizeTimestampToUtc should convert offsets to canonical UTC iso strings'
);

console.log('timezone utilities tests passed');
