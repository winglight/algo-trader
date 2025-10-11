import { createSlice, PayloadAction } from '@reduxjs/toolkit';
import type {
  DepthSnapshot,
  MarketAvailability,
  MarketFallbackMode,
  MarketKlineSnapshot,
  MarketTickerSnapshot,
  SymbolInfo,
  TimeframeOption
} from '@features/dashboard/types';
import { initializeDashboard } from '@store/thunks/initializeDashboard';
import { fetchMarketSnapshot } from '@store/thunks/fetchMarketSnapshot';

type RequestStatus = 'idle' | 'loading' | 'succeeded' | 'failed';

interface MarketState {
  depth: DepthSnapshot | null;
  symbols: SymbolInfo[];
  selectedSymbol: string | null;
  timeframes: TimeframeOption[];
  selectedTimeframe: string | null;
  kline: MarketKlineSnapshot | null;
  availability: MarketAvailability | null;
  ticker: MarketTickerSnapshot | null;
  fallbackMode: MarketFallbackMode | null;
  status: RequestStatus;
  error?: string;
}

const initialState: MarketState = {
  depth: null,
  symbols: [],
  selectedSymbol: null,
  timeframes: [],
  selectedTimeframe: null,
  kline: null,
  availability: null,
  ticker: null,
  fallbackMode: null,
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
    },
    setMarketKlineSnapshot(state, action: PayloadAction<MarketKlineSnapshot | null>) {
      state.kline = action.payload;
    },
    setMarketAvailability(state, action: PayloadAction<MarketAvailability | null>) {
      state.availability = action.payload;
    },
    setTickerSnapshot(state, action: PayloadAction<MarketTickerSnapshot | null>) {
      state.ticker = action.payload;
    },
    setFallbackMode(state, action: PayloadAction<MarketFallbackMode | null>) {
      state.fallbackMode = action.payload;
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
        state.kline = action.payload.snapshot.marketKline ?? state.kline;
        state.availability = action.payload.snapshot.marketAvailability ?? state.availability;
        state.ticker = action.payload.snapshot.marketTicker ?? state.ticker;
      })
      .addCase(initializeDashboard.rejected, (state, action) => {
        state.status = 'failed';
        state.error = action.error.message;
      })
      .addCase(fetchMarketSnapshot.pending, (state) => {
        state.status = 'loading';
        state.error = undefined;
      })
      .addCase(fetchMarketSnapshot.fulfilled, (state, action) => {
        state.status = 'succeeded';
        if (action.payload.kline) {
          state.kline = action.payload.kline;
        }
        state.availability = action.payload.availability ?? null;
        state.ticker = action.payload.ticker ?? null;
      })
      .addCase(fetchMarketSnapshot.rejected, (state, action) => {
        state.status = 'failed';
        state.error = action.error.message;
      });
  }
});

export const {
  setSelectedSymbol,
  setSelectedTimeframe,
  updateDepthSnapshot,
  setMarketKlineSnapshot,
  setMarketAvailability,
  setTickerSnapshot,
  setFallbackMode
} = marketSlice.actions;

export default marketSlice.reducer;
