import { createAsyncThunk } from '@reduxjs/toolkit';
import type { DashboardData, DepthSnapshot, SymbolInfo, TimeframeOption } from '@features/dashboard/types';
import { getDefaultCredentials } from '@services/config';
import { login, fetchCurrentUser, SessionUser } from '@services/authApi';
import {
  fetchAccountPositions,
  fetchAccountSummary,
  mapAccountPositions,
  mapAccountSummary
} from '@services/accountApi';
import { listOrders } from '@services/ordersApi';
import { listNotifications } from '@services/notificationsApi';
import { fetchMarketDirectory } from '@services/marketDirectoryApi';
import { loadMarketSnapshot } from '@services/marketApi';
import {
  fetchRiskEvents,
  fetchRiskMetrics,
  fetchRiskRules,
  mapRiskEvents,
  mapRiskMetrics,
  mapRiskRules
} from '@services/riskApi';
import { listStrategiesMapped } from '@services/strategyApi';
import { setAccountSummary, setPositions } from '@store/slices/accountSlice';
import { setToken } from '@store/slices/authSlice';
import type { RootState } from '@store/index';
import { setRiskEvents, setRiskMetrics } from '@store/slices/riskSlice';

const fallbackTimeframes: TimeframeOption[] = [
  { value: '1m', label: '1分' },
  { value: '5m', label: '5分' },
  { value: '15m', label: '15分' },
  { value: '1h', label: '1小时' },
  { value: '1d', label: '日线' }
];

const createDepthSnapshot = (symbol: string | null): DepthSnapshot => ({
  bids: [],
  asks: [],
  midPrice: null,
  spread: null,
  symbol: symbol ?? undefined,
  updatedAt: new Date().toISOString()
});

const ensureSymbolList = (symbols: SymbolInfo[], fallbackSymbol: string | null): SymbolInfo[] => {
  if (!fallbackSymbol) {
    return symbols;
  }
  if (symbols.some((item) => item.symbol === fallbackSymbol)) {
    return symbols;
  }
  return [{ symbol: fallbackSymbol, description: fallbackSymbol, exchange: '—' }, ...symbols];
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
    let token = state.auth.token;

    if (!token) {
      const credentials = getDefaultCredentials();
      const response = await login(credentials.username, credentials.password);
      token = response.accessToken;
      thunkAPI.dispatch(setToken(token));
    }

    if (!token) {
      throw new Error('无法获取访问令牌');
    }

    const [user, summaryPayload, positionsPayload] = await Promise.all([
      fetchCurrentUser(token),
      fetchAccountSummary(token),
      fetchAccountPositions(token)
    ]);

    const account = mapAccountSummary(summaryPayload);
    const positions = mapAccountPositions(positionsPayload);

    thunkAPI.dispatch(setAccountSummary(account));
    thunkAPI.dispatch(setPositions(positions));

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
    try {
      const directory = await fetchMarketDirectory(token);
      symbols = directory.symbols;
      timeframes = directory.timeframes;
    } catch (error) {
      console.warn('加载行情目录失败，将使用默认周期选项：', error);
    }

    if (!timeframes.length) {
      timeframes = fallbackTimeframes;
    }

    const candidateSymbol =
      symbols[0]?.symbol ??
      positions[0]?.symbol ??
      orders[0]?.symbol ??
      strategies[0]?.symbol ??
      null;

    symbols = ensureSymbolList(symbols, candidateSymbol);

    const selectedSymbol = candidateSymbol ?? symbols[0]?.symbol ?? null;
    const selectedTimeframe = timeframes[0]?.value ?? fallbackTimeframes[0].value;

    let marketKline: DashboardData['marketKline'] = null;
    let marketAvailability: DashboardData['marketAvailability'] = null;
    let marketTicker: DashboardData['marketTicker'] = null;

    if (selectedSymbol && selectedTimeframe) {
      try {
        const marketSnapshot = await loadMarketSnapshot(token, {
          symbol: selectedSymbol,
          timeframe: selectedTimeframe
        });
        marketKline = marketSnapshot.kline ?? null;
        marketAvailability = marketSnapshot.availability ?? null;
        marketTicker = marketSnapshot.ticker ?? null;
      } catch (error) {
        console.warn('加载行情快照失败，将使用空图表：', error);
      }
    }

    const snapshot: DashboardData = {
      account,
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
