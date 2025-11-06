import { createSlice, type PayloadAction } from '@reduxjs/toolkit';
import type { StrategySummary } from '@features/backtest/types';
import { fetchStrategies } from '@store/thunks/strategy';

export interface StrategyState {
  items: StrategySummary[];
  status: 'idle' | 'loading' | 'succeeded' | 'failed';
  error?: string;
  lastFetchedAt?: string | null;
}

const initialState: StrategyState = {
  items: [],
  status: 'idle',
  error: undefined,
  lastFetchedAt: null
};

const strategySlice = createSlice({
  name: 'strategy',
  initialState,
  reducers: {
    setStrategies(state, action: PayloadAction<StrategySummary[]>) {
      state.items = action.payload;
      state.status = 'succeeded';
      state.error = undefined;
      state.lastFetchedAt = new Date().toISOString();
    },
    setStrategyStatus(state, action: PayloadAction<StrategyState['status']>) {
      state.status = action.payload;
    },
    setStrategyError(state, action: PayloadAction<string | undefined>) {
      state.error = action.payload;
    }
  },
  extraReducers: (builder) => {
    builder
      .addCase(fetchStrategies.pending, (state) => {
        state.status = 'loading';
        state.error = undefined;
      })
      .addCase(fetchStrategies.fulfilled, (state, action) => {
        state.items = action.payload;
        state.status = 'succeeded';
        state.error = undefined;
        state.lastFetchedAt = new Date().toISOString();
      })
      .addCase(fetchStrategies.rejected, (state, action) => {
        state.status = 'failed';
        state.error = action.error.message;
      });
  }
});

export const { setStrategies, setStrategyStatus, setStrategyError } = strategySlice.actions;

export default strategySlice.reducer;

export const selectStrategiesState = (state: { strategy: StrategyState }) => state.strategy;
export const selectStrategies = (state: { strategy: StrategyState }) => state.strategy.items;
export const selectStrategiesStatus = (state: { strategy: StrategyState }) => state.strategy.status;
export const selectStrategiesError = (state: { strategy: StrategyState }) => state.strategy.error;

