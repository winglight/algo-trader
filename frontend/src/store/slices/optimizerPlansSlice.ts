import { createSlice, type PayloadAction } from '@reduxjs/toolkit';
import type {
  OptimizerPlan,
  OptimizerPlanCombinationSummaryItem,
  OptimizerPlanReport
} from '@features/optimizerPlans/types';
import type { RequestStatus } from './optimizerSlice';
import {
  createOptimizerPlanThunk,
  deleteOptimizerPlanThunk,
  loadOptimizerPlanReports,
  loadOptimizerPlanCombinationSummary,
  loadOptimizerPlans,
  runOptimizerPlanThunk,
  startOptimizerPlanThunk,
  stopOptimizerPlanThunk,
  stopOptimizerTaskThunk,
  updateOptimizerPlanThunk
} from '@store/thunks/optimizerPlans';

interface OptimizerPlansState {
  plans: OptimizerPlan[];
  status: RequestStatus;
  error?: string;
  selectedPlanId: string | null;
  mutationStatus: RequestStatus;
  mutationError?: string;
  runStatus: RequestStatus;
  runError?: string;
  stopTaskStatus: RequestStatus;
  stopTaskError?: string;
  reports: Record<string, OptimizerPlanReport[]>;
  reportsStatus: RequestStatus;
  reportsError?: string;
  combinationSummary: Record<string, OptimizerPlanCombinationSummaryItem[]>;
  combinationSummaryStatus: Record<string, RequestStatus>;
  combinationSummaryError: Record<string, string | undefined>;
}

const sortPlans = (plans: OptimizerPlan[]): void => {
  plans.sort((left, right) => new Date(right.updatedAt).getTime() - new Date(left.updatedAt).getTime());
};

const initialState: OptimizerPlansState = {
  plans: [],
  status: 'idle',
  selectedPlanId: null,
  mutationStatus: 'idle',
  runStatus: 'idle',
  stopTaskStatus: 'idle',
  reports: {},
  reportsStatus: 'idle',
  combinationSummary: {},
  combinationSummaryStatus: {},
  combinationSummaryError: {}
};

const optimizerPlansSlice = createSlice({
  name: 'optimizerPlans',
  initialState,
  reducers: {
    selectOptimizerPlan(state, action: PayloadAction<string | null>) {
      state.selectedPlanId = action.payload;
    }
  },
  extraReducers: (builder) => {
    builder
      .addCase(loadOptimizerPlans.pending, (state) => {
        state.status = 'loading';
        state.error = undefined;
      })
      .addCase(loadOptimizerPlans.fulfilled, (state, action) => {
        state.status = 'succeeded';
        state.plans = [...action.payload];
        sortPlans(state.plans);
        if (state.selectedPlanId && !state.plans.some((plan) => plan.id === state.selectedPlanId)) {
          state.selectedPlanId = null;
        }
        if (!state.selectedPlanId) {
          state.selectedPlanId = state.plans[0]?.id ?? null;
        }
      })
      .addCase(loadOptimizerPlans.rejected, (state, action) => {
        state.status = 'failed';
        state.error = action.error.message;
      })
      .addCase(createOptimizerPlanThunk.pending, (state) => {
        state.mutationStatus = 'loading';
        state.mutationError = undefined;
      })
      .addCase(createOptimizerPlanThunk.fulfilled, (state, action) => {
        state.mutationStatus = 'succeeded';
        state.plans.unshift(action.payload);
        sortPlans(state.plans);
        state.selectedPlanId = action.payload.id;
      })
      .addCase(createOptimizerPlanThunk.rejected, (state, action) => {
        state.mutationStatus = 'failed';
        state.mutationError = action.error.message;
      })
      .addCase(updateOptimizerPlanThunk.pending, (state) => {
        state.mutationStatus = 'loading';
        state.mutationError = undefined;
      })
      .addCase(updateOptimizerPlanThunk.fulfilled, (state, action) => {
        state.mutationStatus = 'succeeded';
        const index = state.plans.findIndex((plan) => plan.id === action.payload.id);
        if (index === -1) {
          state.plans.push(action.payload);
        } else {
          state.plans[index] = action.payload;
        }
        sortPlans(state.plans);
      })
      .addCase(updateOptimizerPlanThunk.rejected, (state, action) => {
        state.mutationStatus = 'failed';
        state.mutationError = action.error.message;
      })
      .addCase(deleteOptimizerPlanThunk.pending, (state) => {
        state.mutationStatus = 'loading';
        state.mutationError = undefined;
      })
      .addCase(deleteOptimizerPlanThunk.fulfilled, (state, action) => {
        state.mutationStatus = 'succeeded';
        state.plans = state.plans.filter((plan) => plan.id !== action.payload);
        delete state.reports[action.payload];
        delete state.combinationSummary[action.payload];
        delete state.combinationSummaryStatus[action.payload];
        delete state.combinationSummaryError[action.payload];
        if (state.selectedPlanId === action.payload) {
          state.selectedPlanId = state.plans[0]?.id ?? null;
        }
      })
      .addCase(deleteOptimizerPlanThunk.rejected, (state, action) => {
        state.mutationStatus = 'failed';
        state.mutationError =
          (typeof action.payload === 'string' && action.payload) || action.error.message;
      })
      .addCase(startOptimizerPlanThunk.fulfilled, (state, action) => {
        const index = state.plans.findIndex((plan) => plan.id === action.payload.id);
        if (index !== -1) {
          state.plans[index] = action.payload;
          sortPlans(state.plans);
        }
      })
      .addCase(stopOptimizerPlanThunk.fulfilled, (state, action) => {
        const index = state.plans.findIndex((plan) => plan.id === action.payload.id);
        if (index !== -1) {
          state.plans[index] = action.payload;
          sortPlans(state.plans);
        }
      })
      .addCase(runOptimizerPlanThunk.pending, (state) => {
        state.runStatus = 'loading';
        state.runError = undefined;
        state.stopTaskStatus = 'idle';
        state.stopTaskError = undefined;
      })
      .addCase(runOptimizerPlanThunk.fulfilled, (state, action) => {
        state.runStatus = 'succeeded';
        const { plan, report } = action.payload;
        const index = state.plans.findIndex((item) => item.id === plan.id);
        if (index !== -1) {
          state.plans[index] = plan;
        } else {
          state.plans.push(plan);
        }
        sortPlans(state.plans);
        const reports = state.reports[plan.id] ?? [];
        state.reports[plan.id] = [report, ...reports];
      })
      .addCase(runOptimizerPlanThunk.rejected, (state, action) => {
        state.runStatus = 'failed';
        state.runError = (typeof action.payload === 'string' && action.payload) || action.error.message;
      })
      .addCase(stopOptimizerTaskThunk.pending, (state) => {
        state.stopTaskStatus = 'loading';
        state.stopTaskError = undefined;
      })
      .addCase(stopOptimizerTaskThunk.fulfilled, (state, action) => {
        state.stopTaskStatus = 'succeeded';
        const { planId, taskId } = action.payload;
        const planReports = state.reports[planId];
        if (planReports) {
          state.reports[planId] = planReports.map((report) =>
            report.taskId === taskId
              ? { ...report, state: report.state ?? 'stopping', completedAt: report.completedAt }
              : report
          );
        }
      })
      .addCase(stopOptimizerTaskThunk.rejected, (state, action) => {
        state.stopTaskStatus = 'failed';
        state.stopTaskError = action.error.message;
      })
      .addCase(loadOptimizerPlanReports.pending, (state) => {
        state.reportsStatus = 'loading';
        state.reportsError = undefined;
      })
      .addCase(loadOptimizerPlanReports.fulfilled, (state, action) => {
        state.reportsStatus = 'succeeded';
        state.reports[action.payload.planId] = [...action.payload.reports];
      })
      .addCase(loadOptimizerPlanReports.rejected, (state, action) => {
        state.reportsStatus = 'failed';
        state.reportsError = action.error.message;
      })
      .addCase(loadOptimizerPlanCombinationSummary.pending, (state, action) => {
        const planId = action.meta.arg.planId;
        state.combinationSummaryStatus[planId] = 'loading';
        state.combinationSummaryError[planId] = undefined;
      })
      .addCase(loadOptimizerPlanCombinationSummary.fulfilled, (state, action) => {
        state.combinationSummaryStatus[action.payload.planId] = 'succeeded';
        state.combinationSummary[action.payload.planId] = [...action.payload.items];
      })
      .addCase(loadOptimizerPlanCombinationSummary.rejected, (state, action) => {
        const planId = action.meta.arg.planId;
        state.combinationSummaryStatus[planId] = 'failed';
        state.combinationSummaryError[planId] = action.error.message;
      });
  }
});

export const { selectOptimizerPlan } = optimizerPlansSlice.actions;

export default optimizerPlansSlice.reducer;
