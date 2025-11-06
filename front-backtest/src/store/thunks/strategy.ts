import { createAsyncThunk } from '@reduxjs/toolkit';
import type { StrategySummary } from '@features/backtest/types';
import type { RootState } from '@store/index';
import { listStrategies } from '@services/strategyApi';
import { resolveAuthToken } from '@store/utils';

export const fetchStrategies = createAsyncThunk<StrategySummary[], void, { state: RootState }>(
  'strategy/fetchAll',
  async (_, { getState }) => {
    const token = resolveAuthToken(getState());
    return listStrategies(token);
  }
);

