import { createSlice, PayloadAction } from '@reduxjs/toolkit';
import type {
  OptimizerDomCoverageEntry,
  OptimizerFallbackMode,
  OptimizerJobItem,
  OptimizerJobStatus
} from '@features/optimizer/types';
import {
  deleteOptimizerJobThunk,
  loadOptimizerDomCoverage,
  loadOptimizerJobResult,
  loadOptimizerJobs,
  refreshOptimizerJob
} from '@store/thunks/optimizer';

export type RequestStatus = 'idle' | 'loading' | 'succeeded' | 'failed';

interface OptimizerState {
  jobs: OptimizerJobItem[];
  status: RequestStatus;
  error?: string;
  selectedJobId: string | null;
  fallbackMode: OptimizerFallbackMode;
  domCoverage: OptimizerDomCoverageEntry[];
  domCoverageStatus: RequestStatus;
  domCoverageError?: string;
  domCoverageJobId?: string | null;
  domCoverageSymbol?: string | null;
  jobDeletionStatus: Record<string, RequestStatus>;
  jobDeletionError: Record<string, string | undefined>;
}

const initialState: OptimizerState = {
  jobs: [],
  status: 'idle',
  selectedJobId: null,
  fallbackMode: 'websocket',
  domCoverage: [],
  domCoverageStatus: 'idle',
  domCoverageJobId: null,
  domCoverageSymbol: null,
  jobDeletionStatus: {},
  jobDeletionError: {}
};

const sortJobs = (jobs: OptimizerJobItem[]): void => {
  jobs.sort((a, b) => new Date(b.updatedAt).getTime() - new Date(a.updatedAt).getTime());
};

const emptyParameterSpace = () => ({ base: {}, features: {} });

const mergeJob = (
  state: OptimizerState,
  job: OptimizerJobItem,
  { replace }: { replace?: boolean } = {}
) => {
  const index = state.jobs.findIndex((item) => item.id === job.id);
  if (index === -1) {
    state.jobs.push({ ...job, legacyJobId: job.legacyJobId ?? null });
  } else {
    const existing = state.jobs[index];
    if (replace) {
      state.jobs[index] = {
        ...job,
        legacyJobId: job.legacyJobId ?? existing.legacyJobId ?? null
      };
    } else {
      state.jobs[index] = {
        ...existing,
        ...job,
        legacyJobId: job.legacyJobId ?? existing.legacyJobId,
        metadata: job.metadata ?? existing.metadata,
        parameterSpace: job.parameterSpace ?? existing.parameterSpace,
        result: job.result ?? existing.result,
        error: job.error ?? existing.error
      };
    }
  }
  sortJobs(state.jobs);
  if (!state.selectedJobId) {
    state.selectedJobId = state.jobs[0]?.id ?? null;
  }
};

const applyJobList = (state: OptimizerState, jobs: OptimizerJobItem[]) => {
  state.jobs = [...jobs];
  sortJobs(state.jobs);
  const jobIdSet = new Set(state.jobs.map((job) => job.id));
  state.jobDeletionStatus = Object.fromEntries(
    Object.entries(state.jobDeletionStatus).filter(([jobId]) => jobIdSet.has(jobId))
  );
  state.jobDeletionError = Object.fromEntries(
    Object.entries(state.jobDeletionError).filter(([jobId]) => jobIdSet.has(jobId))
  );
  if (state.selectedJobId && !state.jobs.some((job) => job.id === state.selectedJobId)) {
    state.selectedJobId = state.jobs[0]?.id ?? null;
  }
  if (!state.selectedJobId) {
    state.selectedJobId = state.jobs[0]?.id ?? null;
  }
};

const updateJob = (
  state: OptimizerState,
  payload: { id: string; changes: Partial<OptimizerJobItem> }
) => {
  const index = state.jobs.findIndex((job) => job.id === payload.id);
  if (index === -1) {
    const created: OptimizerJobItem = {
      id: payload.id,
      legacyJobId: payload.changes.legacyJobId ?? null,
      planId: payload.changes.planId ?? payload.id,
      strategyId: 'unknown-strategy',
      objective: 'sharpe',
      status: (payload.changes.status ?? 'pending') as OptimizerJobStatus,
      progress: payload.changes.progress ?? 0,
      createdAt: payload.changes.createdAt ?? new Date().toISOString(),
      updatedAt: payload.changes.updatedAt ?? new Date().toISOString(),
      metadata: payload.changes.metadata ?? {},
      parameterSpace: payload.changes.parameterSpace ?? emptyParameterSpace(),
      result: payload.changes.result ?? null,
      error: payload.changes.error ?? null
    };
    state.jobs.push(created);
    sortJobs(state.jobs);
    if (!state.selectedJobId) {
      state.selectedJobId = created.id;
    }
    return;
  }
  const existing = state.jobs[index];
  state.jobs[index] = {
    ...existing,
    ...payload.changes,
    planId: payload.changes.planId ?? existing.planId,
    legacyJobId: payload.changes.legacyJobId ?? existing.legacyJobId,
    metadata: payload.changes.metadata ?? existing.metadata,
    parameterSpace: payload.changes.parameterSpace ?? existing.parameterSpace,
    result: payload.changes.result ?? existing.result,
    error: payload.changes.error ?? existing.error,
    progress: payload.changes.progress ?? existing.progress,
    status: payload.changes.status ?? existing.status,
    updatedAt: payload.changes.updatedAt ?? existing.updatedAt
  };
  sortJobs(state.jobs);
};

const optimizerSlice = createSlice({
  name: 'optimizer',
  initialState,
  reducers: {
    setOptimizerFallbackMode(state, action: PayloadAction<OptimizerFallbackMode>) {
      state.fallbackMode = action.payload;
    },
    setOptimizerJobs(state, action: PayloadAction<OptimizerJobItem[]>) {
      applyJobList(state, action.payload);
    },
    upsertOptimizerJob(state, action: PayloadAction<OptimizerJobItem>) {
      mergeJob(state, action.payload, { replace: true });
    },
    updateOptimizerJob(state, action: PayloadAction<{ id: string; changes: Partial<OptimizerJobItem> }>) {
      updateJob(state, action.payload);
    },
    selectOptimizerJob(state, action: PayloadAction<string | null>) {
      const newSelection = action.payload;
      if (state.selectedJobId !== newSelection) {
        state.domCoverage = [];
        state.domCoverageStatus = newSelection ? 'loading' : 'idle';
        state.domCoverageError = undefined;
        state.domCoverageJobId = null;
        state.domCoverageSymbol = null;
      }
      state.selectedJobId = newSelection;
    }
  },
  extraReducers: (builder) => {
    builder
      .addCase(loadOptimizerJobs.pending, (state) => {
        state.status = 'loading';
        state.error = undefined;
      })
      .addCase(loadOptimizerJobs.fulfilled, (state, action) => {
        state.status = 'succeeded';
        applyJobList(state, action.payload);
      })
      .addCase(loadOptimizerJobs.rejected, (state, action) => {
        state.status = 'failed';
        state.error = action.error.message;
      })
      .addCase(refreshOptimizerJob.fulfilled, (state, action) => {
        mergeJob(state, action.payload, { replace: true });
      })
      .addCase(loadOptimizerJobResult.fulfilled, (state, action) => {
        const { jobId, legacyJobId, planId, status, result, error } = action.payload;
        updateJob(state, {
          id: jobId,
          changes: {
            planId,
            status,
            result,
            legacyJobId,
            error: error ?? null,
            updatedAt: new Date().toISOString()
          }
        });
      })
      .addCase(loadOptimizerDomCoverage.pending, (state, action) => {
        state.domCoverageStatus = 'loading';
        state.domCoverageError = undefined;
        state.domCoverageJobId = action.meta.arg.jobId;
      })
      .addCase(loadOptimizerDomCoverage.fulfilled, (state, action) => {
        state.domCoverageStatus = 'succeeded';
        state.domCoverage = action.payload.coverage;
        state.domCoverageJobId = action.payload.jobId;
        state.domCoverageSymbol = action.payload.symbol;
      })
      .addCase(loadOptimizerDomCoverage.rejected, (state, action) => {
        state.domCoverageStatus = 'failed';
        state.domCoverageError = action.error.message;
        state.domCoverage = [];
        state.domCoverageJobId = action.meta.arg.jobId;
      })
      .addCase(deleteOptimizerJobThunk.pending, (state, action) => {
        const jobId = action.meta.arg.jobId;
        state.jobDeletionStatus[jobId] = 'loading';
        state.jobDeletionError[jobId] = undefined;
      })
      .addCase(deleteOptimizerJobThunk.fulfilled, (state, action) => {
        const jobId = action.payload.jobId;
        state.jobDeletionStatus[jobId] = 'succeeded';
        state.jobDeletionError[jobId] = undefined;
        state.jobs = state.jobs.filter((job) => job.id !== jobId);
        if (state.selectedJobId === jobId) {
          state.selectedJobId = state.jobs[0]?.id ?? null;
        }
        if (state.domCoverageJobId === jobId) {
          state.domCoverage = [];
          state.domCoverageStatus = 'idle';
          state.domCoverageError = undefined;
          state.domCoverageJobId = null;
          state.domCoverageSymbol = null;
        }
        delete state.jobDeletionStatus[jobId];
        delete state.jobDeletionError[jobId];
      })
      .addCase(deleteOptimizerJobThunk.rejected, (state, action) => {
        const jobId = action.meta.arg.jobId;
        state.jobDeletionStatus[jobId] = 'failed';
        state.jobDeletionError[jobId] = action.error.message;
      });
  }
});

export const {
  setOptimizerFallbackMode,
  setOptimizerJobs,
  upsertOptimizerJob,
  updateOptimizerJob,
  selectOptimizerJob
} = optimizerSlice.actions;

export default optimizerSlice.reducer;
