import { createAsyncThunk } from '@reduxjs/toolkit';
import { fetchAccountSummary, fetchAccountPositions, mapAccountSummary, mapAccountPositions } from '@services/accountApi';
import type { RootState } from '@store/index';
import { setAccountSummary, setPositions } from '@store/slices/accountSlice';

const requireToken = (state: RootState): string => {
  const token = state.auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法刷新账户信息');
  }
  return token;
};

export const refreshAccountSummary = createAsyncThunk<void, void, { state: RootState }>(
  'account/refreshSummary',
  async (_, thunkAPI) => {
    const token = requireToken(thunkAPI.getState());
    const payload = await fetchAccountSummary(token);
    thunkAPI.dispatch(setAccountSummary(mapAccountSummary(payload)));
  }
);

export const refreshAccountPositions = createAsyncThunk<void, void, { state: RootState }>(
  'account/refreshPositions',
  async (_, thunkAPI) => {
    const token = requireToken(thunkAPI.getState());
    const payload = await fetchAccountPositions(token);
    thunkAPI.dispatch(setPositions(mapAccountPositions(payload)));
  }
);
