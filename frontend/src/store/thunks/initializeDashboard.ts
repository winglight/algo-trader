import { createAsyncThunk } from '@reduxjs/toolkit';
import type {
  DashboardData,
  DepthSnapshot,
  PositionItem,
  SymbolInfo,
  TimeframeOption
} from '@features/dashboard/types';
import { resolveTickSize, normalizePriceByTick } from '@features/dashboard/utils/priceFormatting';
import { fetchCurrentUser, SessionUser } from '@services/authApi';
import {
  fetchAccountPositions,
  fetchAccountSummary,
  mapAccountPositions,
  mapAccountSummary,
  isAccountServiceUnavailable,
  mergeServiceWarnings,
  ACCOUNT_SERVICE_OFFLINE_MESSAGE
} from '@services/accountApi';
import { listOrders } from '@services/ordersApi';
import { listNotifications } from '@services/notificationsApi';
import { fetchMarketDirectory } from '@services/marketDirectoryApi';
import {
  loadMarketSnapshot,
  MarketApiError,
  resolveDurationSeconds
} from '@services/marketApi';
import type { MarketSnapshotResult } from '@services/marketApi';
import {
  fetchRiskEvents,
  fetchRiskMetrics,
  fetchRiskRules,
  mapRiskEvents,
  mapRiskMetrics,
  mapRiskRules
} from '@services/riskApi';
import { listStrategiesMapped } from '@services/strategyApi';
import { setAccountServiceWarning, setAccountSummary, setPositions } from '@store/slices/accountSlice';
import type { RootState } from '@store/index';
import { setRiskEvents, setRiskMetrics } from '@store/slices/riskSlice';
import { createPublicSessionUser } from '@store/publicSession';

const fallbackTimeframes: TimeframeOption[] = [
  { value: '1m', label: '1分' },
  { value: '5m', label: '5分' },
  { value: '15m', label: '15分' },
  { value: '1h', label: '1小时' }
];
const preferredDefaultTimeframe = '5m';
const preferredDefaultDuration = '1D';
const allowedTimeframeOrder = ['1m', '5m', '15m', '1h'] as const;

const ensureAllowedTimeframes = (options: TimeframeOption[]): TimeframeOption[] => {
  const provided = new Map<string, TimeframeOption>();
  for (const option of options) {
    if (allowedTimeframeOrder.includes(option.value as (typeof allowedTimeframeOrder)[number])) {
      provided.set(option.value, option);
    }
  }
  return allowedTimeframeOrder
    .map((value) => provided.get(value) ?? fallbackTimeframes.find((item) => item.value === value) ?? null)
    .filter((item): item is TimeframeOption => Boolean(item));
};

const createDepthSnapshot = (symbol: string | null): DepthSnapshot => ({
  bids: [],
  asks: [],
  midPrice: null,
  spread: null,
  symbol: symbol ?? undefined,
  updatedAt: new Date().toISOString()
});

const isFiniteNumber = (value: unknown): value is number =>
  typeof value === 'number' && Number.isFinite(value);

const ensureSymbolList = (symbols: SymbolInfo[], fallbackSymbol: string | null): SymbolInfo[] => {
  if (!fallbackSymbol) {
    return symbols;
  }
  if (symbols.some((item) => item.symbol === fallbackSymbol)) {
    return symbols;
  }
  return [
    {
      symbol: fallbackSymbol,
      description: fallbackSymbol,
      exchange: '—',
      tickSize: resolveTickSize(fallbackSymbol),
      secType: null,
      domCapable: null
    },
    ...symbols
  ];
};

const normalizePositionsWithSymbols = (
  positions: PositionItem[],
  symbols: SymbolInfo[]
): PositionItem[] => {
  if (!positions.length || !symbols.length) {
    return positions;
  }

  const bySymbol = new Map<string, SymbolInfo>();
  for (const info of symbols) {
    bySymbol.set(info.symbol.toUpperCase(), info);
    const root = info.symbol ? info.symbol.replace(/\d+.*/, '').toUpperCase() : null;
    if (root && !bySymbol.has(root)) {
      bySymbol.set(root, info);
    }
  }

  let mutated = false;
  const normalized = positions.map((position) => {
    const symbolKey = position.symbol?.toUpperCase() ?? '';
    const rootKey = symbolKey.replace(/\d+.*/, '');
    const info = bySymbol.get(symbolKey) ?? (rootKey ? bySymbol.get(rootKey) : undefined) ?? null;
    const tickSize = info?.tickSize ?? null;
    const normalizedPrice = normalizePriceByTick(position.markPrice, position.symbol, { tickSize });

    if (!isFiniteNumber(normalizedPrice) || normalizedPrice === position.markPrice) {
      return position;
    }

    mutated = true;
    const directionFactor = position.direction === 'long' ? 1 : -1;
    const multiplier = position.multiplier ?? 1;
    const pnl = Number(
      ((normalizedPrice - position.avgPrice) * Math.abs(position.quantity) * multiplier * directionFactor).toFixed(2)
    );

    return {
      ...position,
      markPrice: normalizedPrice,
      pnl
    };
  });

  return mutated ? normalized : positions;
};

const normaliseSymbolCandidate = (value: string | null | undefined): string | null => {
  if (typeof value !== 'string') {
    return null;
  }
  const trimmed = value.trim();
  return trimmed ? trimmed : null;
};

const pickFirstSymbol = <T extends { symbol?: string | null }>(items: T[]): string | null => {
  for (const item of items) {
    const candidate = normaliseSymbolCandidate(item?.symbol);
    if (candidate) {
      return candidate;
    }
  }
  return null;
};

interface InitialSymbolInput {
  preferredSymbol: string | null;
  symbols: SymbolInfo[];
  positions: PositionItem[];
  orders: DashboardData['orders'];
  strategies: DashboardData['strategies'];
}

const resolveInitialSymbol = ({
  preferredSymbol,
  symbols,
  positions,
  orders,
  strategies
}: InitialSymbolInput): string | null => {
  const candidates: Array<string | null> = [
    normaliseSymbolCandidate(preferredSymbol),
    pickFirstSymbol(positions),
    pickFirstSymbol(orders),
    pickFirstSymbol(strategies),
    normaliseSymbolCandidate(symbols[0]?.symbol)
  ];

  for (const candidate of candidates) {
    if (candidate) {
      return candidate;
    }
  }

  return null;
};

export interface DashboardInitializationPayload {
  snapshot: DashboardData;
  user: SessionUser;
  notificationsOverview?: {
    total: number;
    unread: number;
    receivedAt: string;
  };
}

export const initializeDashboard = createAsyncThunk<DashboardInitializationPayload, void, { state: RootState }>(
  'app/initializeDashboard',
  async (_, thunkAPI) => {
    const state = thunkAPI.getState();
    const token = state.auth.token;

    if (!token) {
      throw new Error('未找到有效的访问令牌，请先登录。');
    }

    let user: SessionUser;
    try {
      user = await fetchCurrentUser(token);
    } catch (error) {
      console.warn('获取用户信息失败，将使用访客身份继续：', error);
      user = createPublicSessionUser();
    }

    const [summaryResult, positionsResult] = await Promise.all([
      fetchAccountSummary(token),
      fetchAccountPositions(token)
    ]);

    const summaryOffline = isAccountServiceUnavailable(summaryResult.serviceStatus);
    const positionsOffline = isAccountServiceUnavailable(positionsResult.serviceStatus);
    const warningMessages: string[] = [];

    let account = state.account.summary ?? null;
    if (summaryOffline) {
      warningMessages.push(
        summaryResult.serviceStatus?.trim() || ACCOUNT_SERVICE_OFFLINE_MESSAGE
      );
    } else {
      account = mapAccountSummary(summaryResult.data);
      thunkAPI.dispatch(setAccountSummary(account));
      if (summaryResult.serviceStatus) {
        warningMessages.push(summaryResult.serviceStatus.trim());
      }
    }

    const existingPositions = state.account.positions ?? [];
    let positions = positionsOffline
      ? existingPositions.map((position) => ({ ...position }))
      : mapAccountPositions(positionsResult.data);

    if (positionsOffline) {
      warningMessages.push(
        positionsResult.serviceStatus?.trim() || ACCOUNT_SERVICE_OFFLINE_MESSAGE
      );
    } else if (positionsResult.serviceStatus) {
      warningMessages.push(positionsResult.serviceStatus.trim());
    }

    const serviceWarning =
      mergeServiceWarnings(...warningMessages) ?? (summaryOffline || positionsOffline
        ? ACCOUNT_SERVICE_OFFLINE_MESSAGE
        : null);
    thunkAPI.dispatch(setAccountServiceWarning(serviceWarning));

    let orders: DashboardData['orders'] = [];
    try {
      const ordersResult = await listOrders(token, { page: 1, pageSize: 25 });
      orders = ordersResult.items;
    } catch (error) {
      console.warn('加载订单数据失败，将展示空列表：', error);
    }

    let notifications: DashboardData['notifications'] = [];
    let notificationsOverview: DashboardInitializationPayload['notificationsOverview'] = undefined;
    try {
      const notificationsResult = await listNotifications(token, { limit: 30 });
      notifications = notificationsResult.items;
      notificationsOverview = {
        total: notificationsResult.total,
        unread: notificationsResult.unread,
        receivedAt: new Date().toISOString()
      };
    } catch (error) {
      console.warn('加载通知数据失败，将展示空列表：', error);
      notificationsOverview = {
        total: 0,
        unread: 0,
        receivedAt: new Date().toISOString()
      };
    }

    let strategies: DashboardData['strategies'] = [];
    try {
      strategies = await listStrategiesMapped(token);
    } catch (error) {
      console.warn('加载策略数据失败，将展示空列表：', error);
    }

    let riskRules: DashboardData['riskRules'] = [];
    try {
      const [rulesResponse, metricsResponse, eventsResponse] = await Promise.all([
        fetchRiskRules(token),
        fetchRiskMetrics(token),
        fetchRiskEvents(token, { limit: 30 })
      ]);

      const metrics = mapRiskMetrics(metricsResponse);
      const rules = mapRiskRules(rulesResponse.items ?? [], metrics.rules);
      const events = mapRiskEvents(eventsResponse.items ?? []);

      riskRules = rules;
      thunkAPI.dispatch(setRiskMetrics(metrics));
      thunkAPI.dispatch(setRiskEvents(events));
    } catch (error) {
      console.warn('加载风控数据失败，将使用空数据：', error);
      thunkAPI.dispatch(setRiskMetrics(null));
      thunkAPI.dispatch(setRiskEvents([]));
    }

    let symbols: SymbolInfo[] = [];
    let timeframes: TimeframeOption[] = [];
    let directoryPreferredSymbol: string | null = null;
    try {
      const directory = await fetchMarketDirectory(token);
      symbols = directory.symbols;
      timeframes = ensureAllowedTimeframes(directory.timeframes);
      directoryPreferredSymbol = directory.preferredSymbol ?? null;
    } catch (error) {
      console.warn('加载行情目录失败，将使用默认周期选项：', error);
    }

    if (!timeframes.length) {
      timeframes = ensureAllowedTimeframes(fallbackTimeframes);
    } else {
      timeframes = ensureAllowedTimeframes(timeframes);
    }

    const selectedSymbol = resolveInitialSymbol({
      preferredSymbol: directoryPreferredSymbol,
      symbols,
      positions,
      orders,
      strategies
    });

    const ensuredSymbol =
      selectedSymbol ?? directoryPreferredSymbol ?? symbols[0]?.symbol ?? null;

    symbols = ensureSymbolList(symbols, ensuredSymbol);

    const normalizedPositions = normalizePositionsWithSymbols(positions, symbols);
    if (normalizedPositions !== positions) {
      positions = normalizedPositions;
    }

    if (!positionsOffline) {
      thunkAPI.dispatch(setPositions(positions));
    }

    const selectedTimeframe =
      timeframes.find((item) => item.value === preferredDefaultTimeframe)?.value ??
      timeframes[0]?.value ??
      fallbackTimeframes.find((item) => item.value === preferredDefaultTimeframe)?.value ??
      fallbackTimeframes[0].value;

    let marketKline: DashboardData['marketKline'] = null;
    let marketAvailability: DashboardData['marketAvailability'] = null;
    let marketTicker: DashboardData['marketTicker'] = null;

    if (selectedSymbol && selectedTimeframe) {
      let marketSnapshot: MarketSnapshotResult | null = null;
      try {
        marketSnapshot = await loadMarketSnapshot(token, {
          symbol: selectedSymbol,
          timeframe: selectedTimeframe,
          durationSeconds: resolveDurationSeconds(preferredDefaultDuration) ?? undefined
        });
      } catch (error) {
        if (error instanceof MarketApiError && error.status === 503) {
          // 行情服务暂不可用，保留空快照
        } else {
          console.warn('加载行情快照失败，将使用空图表：', error);
        }
      }
      if (marketSnapshot) {
        marketKline = marketSnapshot.kline ?? null;
        marketAvailability = marketSnapshot.availability ?? null;
        marketTicker = marketSnapshot.ticker ?? null;
      }
    }

    const snapshot: DashboardData = {
      account,
      accountWarning: serviceWarning ?? null,
      positions,
      orders,
      riskRules,
      strategies,
      notifications,
      depth: createDepthSnapshot(selectedSymbol),
      symbols,
      selectedSymbol: selectedSymbol ?? '',
      timeframes,
      selectedTimeframe,
      marketKline,
      marketAvailability,
      marketTicker
    };

    return { snapshot, user, notificationsOverview };
  }
);

export const __TESTING__ = {
  resolveInitialSymbol
};
