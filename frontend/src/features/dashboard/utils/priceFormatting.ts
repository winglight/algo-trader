const INDEX_TICK_VALUES: Record<string, number> = {
  ES: 50,
  MES: 5,
  NQ: 20,
  MNQ: 2,
  YM: 5,
  MYM: 0.5,
  RTY: 5,
  M2K: 5,
  NKD: 5,
  NIY: 5,
  DAX: 25,
  FDAX: 25,
  FDXM: 5,
  FESX: 10,
  IF: 300,
  IH: 300,
  IC: 200,
  IM: 200
};

const DEFAULT_TICK_SIZES: Record<string, number> = {
  ES: 0.25,
  MES: 0.25,
  NQ: 0.25,
  MNQ: 0.25,
  YM: 1,
  MYM: 1,
  RTY: 0.1,
  M2K: 0.1,
  NKD: 5,
  NIY: 5,
  DAX: 0.5,
  FDAX: 0.5,
  FDXM: 0.5,
  FESX: 0.5,
  IF: 0.2,
  IH: 0.2,
  IC: 0.2,
  IM: 0.2
};

export function extractRootSymbol(symbol: string | null | undefined) {
  const match = symbol?.match(/^[A-Za-z]+/);
  return (match ? match[0] : symbol || '').toUpperCase();
}

export function getTickValue(symbol: string | null | undefined) {
  const root = extractRootSymbol(symbol);
  return INDEX_TICK_VALUES[root] ?? 1;
}

export interface PriceNormalizationOptions {
  tickSize?: number | null;
  tickValue?: number | null;
  reference?: number | null;
}

const isFiniteNumber = (value: unknown): value is number =>
  typeof value === 'number' && Number.isFinite(value);

const resolveTickSize = (symbol: string | null | undefined, explicit?: number | null) => {
  if (explicit != null && explicit > 0) {
    return explicit;
  }
  const root = extractRootSymbol(symbol);
  return DEFAULT_TICK_SIZES[root] ?? null;
};

const pickBestCandidate = (candidates: number[], reference: number | null, expected: number | null) => {
  if (!candidates.length) {
    return null;
  }

  let best = candidates[0];

  if (reference && reference > 0) {
    let bestError = Math.abs(best - reference);
    for (const candidate of candidates) {
      const error = Math.abs(candidate - reference);
      if (error < bestError * 0.5) {
        best = candidate;
        bestError = error;
      }
    }
    return best;
  }

  if (expected && expected > 0) {
    let bestScore = Math.abs(Math.log(best) - Math.log(expected));
    for (const candidate of candidates) {
      const score = Math.abs(Math.log(candidate) - Math.log(expected));
      if (score < bestScore * 0.85) {
        best = candidate;
        bestScore = score;
      }
    }
  }

  return best;
};

export function normalizePriceByTick(
  value: number | null | undefined,
  symbol: string | null | undefined,
  options: PriceNormalizationOptions = {}
): number | null {
  if (!isFiniteNumber(value)) {
    return null;
  }

  const tickSize = resolveTickSize(symbol, options.tickSize);
  if (!tickSize || tickSize <= 0) {
    return value;
  }

  const tickValue = options.tickValue ?? getTickValue(symbol);
  const reference = isFiniteNumber(options.reference) ? options.reference : null;

  const candidates = new Set<number>();
  candidates.add(value);

  const upscaled = value / tickSize;
  if (isFiniteNumber(upscaled) && upscaled > 0 && upscaled !== value) {
    candidates.add(Number(upscaled.toFixed(6)));
  }

  const downscaled = value * tickSize;
  if (isFiniteNumber(downscaled) && downscaled > 0 && downscaled !== value) {
    candidates.add(Number(downscaled.toFixed(6)));
  }

  if (tickValue && tickValue > 1) {
    const multiplied = value * tickValue;
    if (isFiniteNumber(multiplied) && multiplied > 0 && multiplied !== value) {
      candidates.add(Number(multiplied.toFixed(6)));
    }
    const divided = value / tickValue;
    if (isFiniteNumber(divided) && divided > 0 && divided !== value) {
      candidates.add(Number(divided.toFixed(6)));
    }
  }

  const evaluated = Array.from(candidates).filter((candidate) => candidate > 0 && Number.isFinite(candidate));

  if (!evaluated.length) {
    return value;
  }

  const expected = tickValue && tickValue > 1 ? tickValue * 100 : null;
  const resolved = pickBestCandidate(evaluated, reference, expected);
  return resolved ?? value;
}

export function formatPriceWithTick(
  value: number | null | undefined,
  symbol: string | null | undefined,
  options: PriceNormalizationOptions = {}
) {
  const normalized = normalizePriceByTick(value, symbol, options);
  if (normalized == null || Number.isNaN(normalized)) {
    return '-';
  }
  return normalized.toLocaleString('en-US', {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2
  });
}

export { resolveTickSize };
