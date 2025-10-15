const ISO_TIMEZONE_SUFFIX = /(Z|z|[+-]\d{2}:?\d{2})$/;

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
    const parsed = Date.parse(candidate);
    if (!Number.isNaN(parsed)) {
      return new Date(parsed).toISOString();
    }
  }
  return null;
};

