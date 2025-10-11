import { createAsyncThunk } from '@reduxjs/toolkit';
import { dashboardMockData } from '@features/dashboard/data';
import type { DashboardData } from '@features/dashboard/types';
import { getDefaultCredentials } from '@services/config';
import { login, fetchCurrentUser, SessionUser } from '@services/authApi';
import {
  fetchAccountPositions,
  fetchAccountSummary,
  mapAccountPositions,
  mapAccountSummary
} from '@services/accountApi';
import { setAccountSummary, setPositions } from '@store/slices/accountSlice';
import { setToken } from '@store/slices/authSlice';
import type { RootState } from '@store/index';
import { loadMarketSnapshot } from '@services/marketApi';
import {
  fetchRiskEvents,
  fetchRiskMetrics,
  fetchRiskRules,
  mapRiskEvents,
  mapRiskMetrics,
  mapRiskRules
} from '@services/riskApi';
import { setRiskEvents, setRiskMetrics } from '@store/slices/riskSlice';

export interface DashboardInitializationPayload {
  snapshot: DashboardData;
  user: SessionUser;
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

    const snapshot: DashboardData = JSON.parse(JSON.stringify(dashboardMockData));
    snapshot.account = mapAccountSummary(summaryPayload);
    snapshot.positions = mapAccountPositions(positionsPayload);

    const symbol = snapshot.selectedSymbol ?? snapshot.symbols[0]?.symbol;
    const timeframe = snapshot.selectedTimeframe ?? snapshot.timeframes[0]?.value ?? '5m';
    if (symbol) {
      try {
        const marketSnapshot = await loadMarketSnapshot(token, {
          symbol,
          timeframe
        });
        snapshot.marketKline = marketSnapshot.kline ?? snapshot.marketKline;
        snapshot.marketAvailability = marketSnapshot.availability ?? snapshot.marketAvailability;
        snapshot.marketTicker = marketSnapshot.ticker ?? snapshot.marketTicker;
      } catch (error) {
        console.warn('加载行情数据失败，将使用占位数据：', error);
      }
    }

    thunkAPI.dispatch(setAccountSummary(snapshot.account));
    thunkAPI.dispatch(setPositions(snapshot.positions));

    try {
      const [rulesResponse, metricsResponse, eventsResponse] = await Promise.all([
        fetchRiskRules(token),
        fetchRiskMetrics(token),
        fetchRiskEvents(token, { limit: 30 })
      ]);

      const metrics = mapRiskMetrics(metricsResponse);
      const rules = mapRiskRules(rulesResponse.items ?? [], metrics.rules);
      const events = mapRiskEvents(eventsResponse.items ?? []);

      snapshot.riskRules = rules;
      thunkAPI.dispatch(setRiskMetrics(metrics));
      thunkAPI.dispatch(setRiskEvents(events));
    } catch (error) {
      console.warn('加载风控数据失败，将使用占位数据：', error);
      thunkAPI.dispatch(setRiskMetrics(null));
      thunkAPI.dispatch(setRiskEvents([]));
    }

    return { snapshot, user };
  }
);
