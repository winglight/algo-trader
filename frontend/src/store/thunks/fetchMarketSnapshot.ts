import { createAsyncThunk } from '@reduxjs/toolkit';
import type { RootState } from '@store/index';
import type { MarketSnapshotResult } from '@services/marketApi';
import { loadMarketSnapshot } from '@services/marketApi';

export interface FetchMarketSnapshotArgs {
  symbol: string;
  timeframe: string;
  durationSeconds?: number;
  refreshAvailability?: boolean;
}

export type FetchMarketSnapshotPayload = MarketSnapshotResult & {
  symbol: string;
  timeframe: string;
};

export const fetchMarketSnapshot = createAsyncThunk<
  FetchMarketSnapshotPayload,
  FetchMarketSnapshotArgs,
  { state: RootState }
>(
  'market/fetchSnapshot',
  async ({ symbol, timeframe, durationSeconds, refreshAvailability }, thunkAPI) => {
  const state = thunkAPI.getState();
  const token = state.auth.token;
  if (!token) {
    throw new Error('缺少访问令牌，无法获取行情数据');
  }

  const snapshot = await loadMarketSnapshot(token, {
    symbol,
    timeframe,
    durationSeconds,
    refreshAvailability,
    ownerId: state.realtime.clientId ? `ws:${state.realtime.clientId}` : undefined
  });

  return {
    ...snapshot,
    symbol,
    timeframe
  };
}
);
