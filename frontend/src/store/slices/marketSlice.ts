import { createSlice, PayloadAction } from '@reduxjs/toolkit';
import type {
  DepthSnapshot,
  SymbolInfo,
  TimeframeOption
} from '@features/dashboard/types';
import { initializeDashboard } from '@store/thunks/initializeDashboard';

type RequestStatus = 'idle' | 'loading' | 'succeeded' | 'failed';

interface MarketState {
  depth: DepthSnapshot | null;
  symbols: SymbolInfo[];
  selectedSymbol: string | null;
  timeframes: TimeframeOption[];
  selectedTimeframe: string | null;
  status: RequestStatus;
  error?: string;
}

const initialState: MarketState = {
  depth: null,
  symbols: [],
  selectedSymbol: null,
  timeframes: [],
  selectedTimeframe: null,
  status: 'idle'
};

const marketSlice = createSlice({
  name: 'market',
  initialState,
  reducers: {
    setSelectedSymbol(state, action: PayloadAction<string>) {
      state.selectedSymbol = action.payload;
    },
    setSelectedTimeframe(state, action: PayloadAction<string>) {
      state.selectedTimeframe = action.payload;
    },
    updateDepthSnapshot(state, action: PayloadAction<DepthSnapshot>) {
      state.depth = action.payload;
    }
  },
  extraReducers: (builder) => {
    builder
      .addCase(initializeDashboard.pending, (state) => {
        state.status = 'loading';
        state.error = undefined;
      })
      .addCase(initializeDashboard.fulfilled, (state, action) => {
        const { depth, symbols, selectedSymbol, timeframes, selectedTimeframe } =
          action.payload.snapshot;
        state.status = 'succeeded';
        state.depth = depth;
        state.symbols = symbols;
        state.selectedSymbol = selectedSymbol;
        state.timeframes = timeframes;
        state.selectedTimeframe = selectedTimeframe;
      })
      .addCase(initializeDashboard.rejected, (state, action) => {
        state.status = 'failed';
        state.error = action.error.message;
      });
  }
});

export const { setSelectedSymbol, setSelectedTimeframe, updateDepthSnapshot } = marketSlice.actions;

export default marketSlice.reducer;
