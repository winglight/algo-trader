import { createSlice, PayloadAction } from '@reduxjs/toolkit';

interface BacktestRun {
  id: string;
  name: string;
  strategyId: string;
  symbol: string;
  timeframe: string;
  status: 'running' | 'completed' | 'failed';
  createdAt: string;
  updatedAt: string;
}

interface BacktestStreamEvent {
  runId: string;
  type: 'history' | 'log' | 'metric' | 'status';
  payload: any;
  receivedAt: number;
}

interface BacktestState {
  runs: BacktestRun[];
  logsByRun: Record<string, any[]>;
  metricsByRun: Record<string, any[]>;
  accountByRun: Record<string, any>;
  artifactsByRun: Record<string, any[]>;
  stream: {
    lastEvent?: BacktestStreamEvent | null;
  };
}

const initialState: BacktestState = {
  runs: [],
  logsByRun: {},
  metricsByRun: {},
  accountByRun: {},
  artifactsByRun: {},
  stream: {},
};

const backtestSlice = createSlice({
  name: 'backtest',
  initialState,
  reducers: {
    setBacktestRuns: (state, action: PayloadAction<BacktestRun[]>) => {
      state.runs = action.payload;
    },
    handleStreamEvent: (state, action: PayloadAction<BacktestStreamEvent>) => {
      const event = action.payload;
      state.stream.lastEvent = event;

      switch (event.type) {
        case 'history':
          // Handle history event
          if (event.payload.logs) {
            state.logsByRun[event.runId] = event.payload.logs;
          }
          if (event.payload.metrics) {
            state.metricsByRun[event.runId] = event.payload.metrics;
          }
          if (event.payload.account) {
            state.accountByRun[event.runId] = event.payload.account;
          }
          if (event.payload.artifacts) {
            state.artifactsByRun[event.runId] = event.payload.artifacts;
          }
          break;
        case 'log':
          // Handle log event
          if (!state.logsByRun[event.runId]) {
            state.logsByRun[event.runId] = [];
          }
          state.logsByRun[event.runId].push(event.payload);
          break;
        case 'metric':
          // Handle metric event
          if (!state.metricsByRun[event.runId]) {
            state.metricsByRun[event.runId] = [];
          }
          state.metricsByRun[event.runId].push(event.payload);
          break;
        case 'status':
          // Handle status event
          const run = state.runs.find(run => run.id === event.runId);
          if (run) {
            run.status = event.payload.status;
            run.updatedAt = event.payload.updatedAt;
          }
          break;
      }
    },
  },
});

export const { setBacktestRuns, handleStreamEvent } = backtestSlice.actions;
export default backtestSlice.reducer;