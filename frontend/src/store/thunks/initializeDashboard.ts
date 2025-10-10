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

    thunkAPI.dispatch(setAccountSummary(snapshot.account));
    thunkAPI.dispatch(setPositions(snapshot.positions));

    return { snapshot, user };
  }
);
