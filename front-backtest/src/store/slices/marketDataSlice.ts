import { createSlice, type PayloadAction } from '@reduxjs/toolkit';
import type {
  MarketDataBackfillJob,
  MarketDataRange
} from '@features/backtest/types';
import { fetchMarketDataRangesThunk, requestMarketDataBackfillThunk } from '@store/thunks/marketData';
import type { MarketDataRangeQuery } from '@services/marketDataApi';

export interface MarketDataState {
  symbol: string | null;
  dataType: string | null;
  ranges: MarketDataRange[];
  status: 'idle' | 'loading' | 'succeeded' | 'failed';
  error?: string;
  preferredSymbol?: string | null;
  lastRefreshed?: string | null;
  lastQuery?: MarketDataRangeQuery | null;
  backfillStatus: 'idle' | 'loading' | 'succeeded' | 'failed';
  backfillError?: string;
  lastBackfillJob?: MarketDataBackfillJob | null;
}

const initialState: MarketDataState = {
  symbol: null,
  dataType: null,
  ranges: [],
  status: 'idle',
  error: undefined,
  preferredSymbol: null,
  lastRefreshed: null,
  lastQuery: null,
  backfillStatus: 'idle',
  backfillError: undefined,
  lastBackfillJob: null
};

const marketDataSlice = createSlice({
  name: 'marketData',
  initialState,
  reducers: {
    resetMarketDataState(state) {
      state.symbol = null;
      state.dataType = null;
      state.ranges = [];
      state.status = 'idle';
      state.error = undefined;
      state.preferredSymbol = null;
      state.lastRefreshed = null;
      state.lastQuery = null;
    },
    resetBackfillState(state) {
      state.backfillStatus = 'idle';
      state.backfillError = undefined;
      state.lastBackfillJob = null;
    },
    setBackfillStatus(state, action: PayloadAction<MarketDataState['backfillStatus']>) {
      state.backfillStatus = action.payload;
    }
  },
  extraReducers: (builder) => {
    builder
      .addCase(fetchMarketDataRangesThunk.pending, (state, action) => {
        state.status = 'loading';
        state.error = undefined;
        state.lastQuery = action.meta.arg;
      })
      .addCase(fetchMarketDataRangesThunk.fulfilled, (state, action) => {
        const { response, query } = action.payload;
        state.symbol = query.symbol ?? null;
        state.dataType = query.dataType ?? null;
        state.ranges = response.items ?? [];
        state.status = 'succeeded';
        state.error = undefined;
        state.preferredSymbol = response.preferredSymbol ?? null;
        state.lastRefreshed = response.lastRefreshed ?? null;
        state.lastQuery = query;
      })
      .addCase(fetchMarketDataRangesThunk.rejected, (state, action) => {
        state.status = 'failed';
        state.error = action.error.message;
      })
      .addCase(requestMarketDataBackfillThunk.pending, (state) => {
        state.backfillStatus = 'loading';
        state.backfillError = undefined;
      })
      .addCase(requestMarketDataBackfillThunk.fulfilled, (state, action) => {
        state.backfillStatus = 'succeeded';
        state.backfillError = undefined;
        state.lastBackfillJob = action.payload.job;
      })
      .addCase(requestMarketDataBackfillThunk.rejected, (state, action) => {
        state.backfillStatus = 'failed';
        state.backfillError = action.error.message;
      });
  }
});

export const { resetMarketDataState, resetBackfillState, setBackfillStatus } = marketDataSlice.actions;

export default marketDataSlice.reducer;

export const selectMarketDataState = (state: { marketData: MarketDataState }) => state.marketData;
export const selectMarketDataRanges = (state: { marketData: MarketDataState }) => state.marketData.ranges;
export const selectMarketDataStatus = (state: { marketData: MarketDataState }) => state.marketData.status;
export const selectMarketDataBackfillStatus = (state: { marketData: MarketDataState }) =>
  state.marketData.backfillStatus;
export const selectMarketDataBackfillJob = (state: { marketData: MarketDataState }) =>
  state.marketData.lastBackfillJob;
export const selectMarketDataError = (state: { marketData: MarketDataState }) => state.marketData.error;
export const selectMarketDataBackfillError = (state: { marketData: MarketDataState }) =>
  state.marketData.backfillError;

