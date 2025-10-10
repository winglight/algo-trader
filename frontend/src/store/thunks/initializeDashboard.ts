import { createAsyncThunk } from '@reduxjs/toolkit';
import { fetchCurrentUser, fetchDashboardSnapshot, SessionUser } from '@services/mockApi';
import type { DashboardData } from '@features/dashboard/types';

export interface DashboardInitializationPayload {
  snapshot: DashboardData;
  user: SessionUser;
}

export const initializeDashboard = createAsyncThunk<DashboardInitializationPayload>(
  'app/initializeDashboard',
  async () => {
    const [snapshot, user] = await Promise.all([
      fetchDashboardSnapshot(),
      fetchCurrentUser()
    ]);

    return { snapshot, user };
  }
);
