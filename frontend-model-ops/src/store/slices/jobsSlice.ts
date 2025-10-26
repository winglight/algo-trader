import { createSlice, PayloadAction } from '@reduxjs/toolkit';

export interface JobSummary {
  id: string;
  name: string;
  status: 'queued' | 'running' | 'succeeded' | 'failed';
  updatedAt: string;
}

export interface JobsState {
  items: JobSummary[];
  status: 'idle' | 'loading' | 'ready';
}

const initialState: JobsState = {
  items: [],
  status: 'idle'
};

const jobsSlice = createSlice({
  name: 'jobs',
  initialState,
  reducers: {
    setJobs(state, action: PayloadAction<JobSummary[]>) {
      state.items = action.payload;
      state.status = 'ready';
    },
    upsertJob(state, action: PayloadAction<JobSummary>) {
      const index = state.items.findIndex((job) => job.id === action.payload.id);
      if (index >= 0) {
        state.items[index] = action.payload;
      } else {
        state.items.unshift(action.payload);
      }
    },
    setStatus(state, action: PayloadAction<JobsState['status']>) {
      state.status = action.payload;
    }
  }
});

export const { setJobs, upsertJob, setStatus } = jobsSlice.actions;

export const selectJobs = (state: { jobs: JobsState }) => state.jobs.items;
export const selectJobsStatus = (state: { jobs: JobsState }) => state.jobs.status;

// Placeholder selector for future LLM tool integration.
export const selectLLMJobInsights = () => [];

export default jobsSlice.reducer;
