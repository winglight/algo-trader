import { createSlice, PayloadAction } from '@reduxjs/toolkit';
import type { StrategyItem } from '@features/dashboard/types';
import { initializeDashboard } from '@store/thunks/initializeDashboard';

type RequestStatus = 'idle' | 'loading' | 'succeeded' | 'failed';

interface StrategiesState {
  items: StrategyItem[];
  status: RequestStatus;
  error?: string;
}

const initialState: StrategiesState = {
  items: [],
  status: 'idle'
};

const strategiesSlice = createSlice({
  name: 'strategies',
  initialState,
  reducers: {
    upsertStrategy(state, action: PayloadAction<StrategyItem>) {
      const index = state.items.findIndex((strategy) => strategy.id === action.payload.id);
      if (index === -1) {
        state.items.push(action.payload);
        return;
      }
      state.items[index] = action.payload;
    },
    updateStrategyStatus(
      state,
      action: PayloadAction<{ id: string; changes: Partial<StrategyItem> }>
    ) {
      const index = state.items.findIndex((strategy) => strategy.id === action.payload.id);
      if (index === -1) {
        return;
      }
      state.items[index] = { ...state.items[index], ...action.payload.changes };
    }
  },
  extraReducers: (builder) => {
    builder
      .addCase(initializeDashboard.pending, (state) => {
        state.status = 'loading';
        state.error = undefined;
      })
      .addCase(initializeDashboard.fulfilled, (state, action) => {
        state.status = 'succeeded';
        state.items = action.payload.snapshot.strategies;
      })
      .addCase(initializeDashboard.rejected, (state, action) => {
        state.status = 'failed';
        state.error = action.error.message;
      });
  }
});

export const { upsertStrategy, updateStrategyStatus } = strategiesSlice.actions;

export default strategiesSlice.reducer;
