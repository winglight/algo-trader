import { createSlice, PayloadAction } from '@reduxjs/toolkit';
import type {
  OptimizerDomCoverageEntry,
  OptimizerFallbackMode,
  OptimizerJobItem,
  OptimizerJobStatus
} from '@features/optimizer/types';
import {
  loadOptimizerDomCoverage,
  loadOptimizerJobResult,
  loadOptimizerJobs,
  refreshOptimizerJob,
  submitOptimizerJob
} from '@store/thunks/optimizer';

export type RequestStatus = 'idle' | 'loading' | 'succeeded' | 'failed';

interface OptimizerState {
  jobs: OptimizerJobItem[];
  status: RequestStatus;
  error?: string;
  selectedJobId: string | null;
  fallbackMode: OptimizerFallbackMode;
  submissionStatus: RequestStatus;
  submissionError?: string;
  lastSubmissionJobId?: string | null;
  domCoverage: OptimizerDomCoverageEntry[];
  domCoverageStatus: RequestStatus;
  domCoverageError?: string;
  domCoverageJobId?: string | null;
  domCoverageSymbol?: string | null;
}

const initialState: OptimizerState = {
  jobs: [],
  status: 'idle',
  selectedJobId: null,
  fallbackMode: 'websocket',
  submissionStatus: 'idle',
  domCoverage: [],
  domCoverageStatus: 'idle',
  domCoverageJobId: null,
  domCoverageSymbol: null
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
    state.jobs.push(job);
  } else {
    state.jobs[index] = replace ? job : { ...state.jobs[index], ...job };
  }
  sortJobs(state.jobs);
  if (!state.selectedJobId) {
    state.selectedJobId = state.jobs[0]?.id ?? null;
  }
};

const applyJobList = (state: OptimizerState, jobs: OptimizerJobItem[]) => {
  state.jobs = [...jobs];
  sortJobs(state.jobs);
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
    },
    setOptimizerSubmissionError(state, action: PayloadAction<string | undefined>) {
      state.submissionError = action.payload;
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
      .addCase(submitOptimizerJob.pending, (state) => {
        state.submissionStatus = 'loading';
        state.submissionError = undefined;
        state.lastSubmissionJobId = undefined;
      })
      .addCase(submitOptimizerJob.fulfilled, (state, action) => {
        state.submissionStatus = 'succeeded';
        state.lastSubmissionJobId = action.payload.id;
        mergeJob(state, action.payload, { replace: true });
        state.selectedJobId = action.payload.id;
      })
      .addCase(submitOptimizerJob.rejected, (state, action) => {
        state.submissionStatus = 'failed';
        state.submissionError = action.error.message;
      })
      .addCase(loadOptimizerJobResult.fulfilled, (state, action) => {
        const { jobId, status, result, error } = action.payload;
        updateJob(state, {
          id: jobId,
          changes: {
            status,
            result,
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
      });
  }
});

export const {
  setOptimizerFallbackMode,
  setOptimizerJobs,
  upsertOptimizerJob,
  updateOptimizerJob,
  selectOptimizerJob,
  setOptimizerSubmissionError
} = optimizerSlice.actions;

export default optimizerSlice.reducer;
