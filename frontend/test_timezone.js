
const ISO_TIMEZONE_SUFFIX = /(Z|z|[+-]\d{2}:?\d{2})$/;

const ensureTimePortion = (value) => {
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

const sanitizeFractionalSeconds = (value) => {
  if (!value.includes('.')) {
    return value;
  }
  return value.replace(/(\.\d{3})\d+(?=(?:Z|z|[+-]\d{2}:?\d{2})?$)/, '$1');
};

const sanitizeCommonTimestampInput = (value) => {
  let sanitized = value;

  sanitized = sanitized
    .replace(/[\u00a0\u2007\u202f\u3000\ufeff]/gu, ' ')
    .replace(/[/\u2215\u2044\uff0f]/gu, '-')
    .replace(/[\uff1a\u2236\ufe55\uff1b]/gu, ':')
    .replace(/[年月]/gu, '-')
    .replace(/[日号]/gu, '')
    .replace(/[时時]/gu, ':')
    .replace(/分/gu, ':')
    .replace(/秒/gu, '')
    .replace(/[，、\uff0c\uff64]/gu, ',');

  sanitized = sanitized
    .replace(/\s*([+-]\d{2}:?\d{2})$/u, '$1')
    .replace(/\s*(Z)$/iu, '$1')
    .replace(/\s+/g, ' ')
    .trim();

  return sanitized;
};

const buildCandidates = (value) => {
  const normalizedInput = sanitizeCommonTimestampInput(value);
  if (!normalizedInput) {
    return [];
  }

  const base = ensureTimePortion(normalizedInput);
  if (!base) {
    return [];
  }
  const hasZone = ISO_TIMEZONE_SUFFIX.test(base);
  if (hasZone) {
    return [base];
  }

  const hadSlashDelimiter = /[/\u2215\u2044\uff0f]/u.test(value);
  const hadTimeSeparator = normalizedInput.includes('T') || normalizedInput.includes(' ');
  const hadExplicitT = normalizedInput.includes('T');
  const preferUtcWhenNoZone = hadTimeSeparator && !hadExplicitT && !hadSlashDelimiter;
  
  console.log(`Debug: value="${value}", hadSlash=${hadSlashDelimiter}, preferUtc=${preferUtcWhenNoZone}`);

  if (preferUtcWhenNoZone) {
    return [`${base}Z`, base];
  }
  return [base, `${base}Z`];
};

const normalizeTimestampToUtc = (value) => {
  if (typeof value !== 'string') {
    return null;
  }
  const trimmed = value.trim();
  if (!trimmed) {
    return null;
  }
  const candidates = buildCandidates(trimmed);
  for (const candidate of candidates) {
    const parsed = new Date(sanitizeFractionalSeconds(candidate));
    if (!Number.isNaN(parsed.getTime())) {
      return parsed.toISOString();
    }
  }
  return null;
};

const testCases = [
  '2025/12/26 13:21:00',
  '2025-12-26 13:21:00',
];

testCases.forEach(tc => {
  const res = normalizeTimestampToUtc(tc);
  console.log(`Input: "${tc}" -> Normalized: ${res}`);
});
