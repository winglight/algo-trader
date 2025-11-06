import { createAsyncThunk } from '@reduxjs/toolkit';
import type { RootState } from '@store/index';
import type {
  MarketDataBackfillResponse,
  MarketDataRangeResponse
} from '@features/backtest/types';
import {
  fetchMarketDataRanges,
  requestMarketDataBackfill,
  type MarketDataBackfillRequest,
  type MarketDataRangeQuery
} from '@services/marketDataApi';
import { resolveAuthToken } from '@store/utils';

export const fetchMarketDataRangesThunk = createAsyncThunk<
  { response: MarketDataRangeResponse; query: MarketDataRangeQuery },
  MarketDataRangeQuery,
  { state: RootState }
>('marketData/fetchRanges', async (query, { getState }) => {
  const token = resolveAuthToken(getState());
  const response = await fetchMarketDataRanges(token, query);
  return { response, query };
});

export const requestMarketDataBackfillThunk = createAsyncThunk<
  MarketDataBackfillResponse,
  MarketDataBackfillRequest,
  { state: RootState }
>('marketData/requestBackfill', async (payload, { getState }) => {
  const token = resolveAuthToken(getState());
  return requestMarketDataBackfill(token, payload);
});

