const getEnvRecord = (): Record<string, string | undefined> => {
  const metaEnv = (import.meta as unknown as { env?: Record<string, string | undefined> }).env;
  if (metaEnv) {
    return metaEnv;
  }
  const globalEnv = (globalThis as { __VITE_ENV__?: Record<string, string | undefined> }).__VITE_ENV__;
  if (globalEnv) {
    return globalEnv;
  }
  const processEnv = (globalThis as { process?: { env?: Record<string, string | undefined> } }).process?.env;
  if (processEnv) {
    return processEnv;
  }
  return {};
};

const env = getEnvRecord();

const toNumber = (value: string | undefined, fallback: number): number => {
  if (typeof value !== 'string') {
    return fallback;
  }
  const parsed = Number(value.trim());
  if (Number.isFinite(parsed)) {
    return parsed;
  }
  return fallback;
};

const toPositiveNumber = (value: string | undefined, fallback: number): number => {
  const parsed = toNumber(value, fallback);
  return parsed > 0 ? parsed : fallback;
};

const parseLeverageOverrides = (value: string | undefined): Record<string, number> => {
  if (!value) {
    return {};
  }
  return value
    .split(',')
    .map((item) => item.trim())
    .filter(Boolean)
    .reduce<Record<string, number>>((accumulator, entry) => {
      const [symbolPart, leveragePart] = entry.split(':');
      if (!symbolPart || !leveragePart) {
        return accumulator;
      }
      const normalizedSymbol = symbolPart.trim().toUpperCase();
      if (!normalizedSymbol) {
        return accumulator;
      }
      const leverage = Number(leveragePart.trim());
      if (!Number.isFinite(leverage) || leverage <= 0) {
        return accumulator;
      }
      accumulator[normalizedSymbol] = leverage;
      return accumulator;
    }, {});
};

const STOP_LOSS_RATIO = Math.abs(toNumber(env.VITE_RISK_STOP_LOSS_RATIO, 0.01));
const TAKE_PROFIT_RATIO = Math.abs(toNumber(env.VITE_RISK_TAKE_PROFIT_RATIO, 0.02));
const DEFAULT_LEVERAGE = toPositiveNumber(env.VITE_RISK_DEFAULT_LEVERAGE, 1);
const DEFAULT_FUTURES_LEVERAGE = toPositiveNumber(env.VITE_RISK_DEFAULT_FUTURES_LEVERAGE, 20);
const LEVERAGE_OVERRIDES = parseLeverageOverrides(env.VITE_RISK_LEVERAGE_OVERRIDES);

const extractRootSymbol = (symbol: string | null | undefined): string | null => {
  if (!symbol) {
    return null;
  }
  const match = symbol.match(/^[A-Za-z]+/);
  return match ? match[0].toUpperCase() : symbol.toUpperCase();
};

const isLikelyFuturesSymbol = (symbol: string): boolean => {
  if (!symbol) {
    return false;
  }
  if (/\/|\./.test(symbol)) {
    return false;
  }
  return /\d/.test(symbol);
};

export interface RiskRatioConfig {
  stopLossRatio: number;
  takeProfitRatio: number;
  defaultLeverage: number;
  futuresLeverage: number;
  leverageOverrides: Record<string, number>;
}

export const getRiskRatioConfig = (): RiskRatioConfig => ({
  stopLossRatio: STOP_LOSS_RATIO,
  takeProfitRatio: TAKE_PROFIT_RATIO,
  defaultLeverage: DEFAULT_LEVERAGE,
  futuresLeverage: DEFAULT_FUTURES_LEVERAGE,
  leverageOverrides: LEVERAGE_OVERRIDES
});

export const getLeverageForSymbol = (symbol: string | null | undefined): number => {
  const root = extractRootSymbol(symbol);
  if (root && LEVERAGE_OVERRIDES[root]) {
    return LEVERAGE_OVERRIDES[root];
  }
  if (typeof symbol === 'string' && isLikelyFuturesSymbol(symbol)) {
    return DEFAULT_FUTURES_LEVERAGE;
  }
  return DEFAULT_LEVERAGE;
};

export interface RiskTargetComputationInput {
  symbol: string;
  avgPrice: number;
  direction: 'long' | 'short';
}

export interface RiskTargetComputationResult {
  stopLossPrice: number;
  takeProfitPrice: number;
  stopLossOffset: number;
  takeProfitOffset: number;
  leverage: number;
  stopLossRatio: number;
  takeProfitRatio: number;
}

export const computeRiskTargets = (
  input: RiskTargetComputationInput
): RiskTargetComputationResult | null => {
  if (!input || !Number.isFinite(input.avgPrice) || input.avgPrice <= 0) {
    return null;
  }
  const config = getRiskRatioConfig();
  const leverage = getLeverageForSymbol(input.symbol);
  const safeLeverage = leverage > 0 ? leverage : 1;

  const stopLossPercent = config.stopLossRatio / safeLeverage;
  const takeProfitPercent = config.takeProfitRatio / safeLeverage;

  const directionSign = input.direction === 'short' ? -1 : 1;

  const stopLossPrice = input.avgPrice * (1 - directionSign * stopLossPercent);
  const takeProfitPrice = input.avgPrice * (1 + directionSign * takeProfitPercent);

  const stopLossOffset = stopLossPrice - input.avgPrice;
  const takeProfitOffset = takeProfitPrice - input.avgPrice;

  return {
    stopLossPrice,
    takeProfitPrice,
    stopLossOffset,
    takeProfitOffset,
    leverage: safeLeverage,
    stopLossRatio: config.stopLossRatio,
    takeProfitRatio: config.takeProfitRatio
  };
};

export const computeExpectedPnl = (
  basePrice: number | null | undefined,
  targetPrice: number | null | undefined,
  quantity: number | null | undefined,
  direction: 'long' | 'short' | null | undefined
): number | null => {
  if (
    basePrice == null ||
    targetPrice == null ||
    quantity == null ||
    !Number.isFinite(basePrice) ||
    !Number.isFinite(targetPrice) ||
    !Number.isFinite(quantity) ||
    quantity === 0
  ) {
    return null;
  }
  const signedQuantity = direction === 'short' ? -Math.abs(quantity) : Math.abs(quantity);
  return (targetPrice - basePrice) * signedQuantity;
};
