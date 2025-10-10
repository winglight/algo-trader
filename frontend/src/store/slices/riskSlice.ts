import { createSlice, PayloadAction } from '@reduxjs/toolkit';
import type { RiskRuleItem } from '@features/dashboard/types';
import { initializeDashboard } from '@store/thunks/initializeDashboard';

type RequestStatus = 'idle' | 'loading' | 'succeeded' | 'failed';

interface RiskState {
  rules: RiskRuleItem[];
  status: RequestStatus;
  error?: string;
}

const initialState: RiskState = {
  rules: [],
  status: 'idle'
};

const riskSlice = createSlice({
  name: 'risk',
  initialState,
  reducers: {
    upsertRiskRule(state, action: PayloadAction<RiskRuleItem>) {
      const index = state.rules.findIndex((rule) => rule.id === action.payload.id);
      if (index === -1) {
        state.rules.push(action.payload);
        return;
      }
      state.rules[index] = action.payload;
    },
    removeRiskRule(state, action: PayloadAction<string>) {
      state.rules = state.rules.filter((rule) => rule.id !== action.payload);
    },
    toggleRiskRule(state, action: PayloadAction<{ id: string; enabled: boolean }>) {
      const rule = state.rules.find((item) => item.id === action.payload.id);
      if (!rule) {
        return;
      }
      rule.enabled = action.payload.enabled;
      rule.updatedAt = new Date().toISOString();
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
        state.rules = action.payload.snapshot.riskRules;
      })
      .addCase(initializeDashboard.rejected, (state, action) => {
        state.status = 'failed';
        state.error = action.error.message;
      });
  }
});

export const { upsertRiskRule, removeRiskRule, toggleRiskRule } = riskSlice.actions;

export default riskSlice.reducer;
