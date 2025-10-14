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

export function extractRootSymbol(symbol: string | null | undefined) {
  const match = symbol?.match(/^[A-Za-z]+/);
  return (match ? match[0] : symbol || '').toUpperCase();
}

export function getTickValue(symbol: string | null | undefined) {
  const root = extractRootSymbol(symbol);
  return INDEX_TICK_VALUES[root] ?? 1;
}

export function formatPriceWithTick(
  value: number | null | undefined,
  symbol: string | null | undefined
) {
  if (value == null || Number.isNaN(value)) {
    return '-';
  }
  const tickValue = getTickValue(symbol);
  const normalized = tickValue ? value / tickValue : value;
  return normalized.toLocaleString('en-US', {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2
  });
}
