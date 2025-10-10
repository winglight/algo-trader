import { createSlice, PayloadAction } from '@reduxjs/toolkit';
import type { AccountSummary, PositionItem } from '@features/dashboard/types';
import { initializeDashboard } from '@store/thunks/initializeDashboard';

type RequestStatus = 'idle' | 'loading' | 'succeeded' | 'failed';

interface AccountState {
  summary: AccountSummary | null;
  positions: PositionItem[];
  status: RequestStatus;
  error?: string;
}

const initialState: AccountState = {
  summary: null,
  positions: [],
  status: 'idle'
};

const accountSlice = createSlice({
  name: 'account',
  initialState,
  reducers: {
    setAccountSummary(state, action: PayloadAction<AccountSummary>) {
      state.summary = action.payload;
    },
    setPositions(state, action: PayloadAction<PositionItem[]>) {
      state.positions = action.payload;
    },
    updateAccountSummary(state, action: PayloadAction<Partial<AccountSummary>>) {
      if (!state.summary) {
        return;
      }
      state.summary = { ...state.summary, ...action.payload };
    },
    upsertPosition(state, action: PayloadAction<PositionItem>) {
      const index = state.positions.findIndex((position) => position.id === action.payload.id);
      if (index === -1) {
        state.positions.push(action.payload);
        return;
      }
      state.positions[index] = action.payload;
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
        state.summary = action.payload.snapshot.account;
        state.positions = action.payload.snapshot.positions;
      })
      .addCase(initializeDashboard.rejected, (state, action) => {
        state.status = 'failed';
        state.error = action.error.message;
      });
  }
});

export const { setAccountSummary, setPositions, updateAccountSummary, upsertPosition } =
  accountSlice.actions;

export default accountSlice.reducer;
