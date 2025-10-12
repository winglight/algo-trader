import { createSlice, PayloadAction } from '@reduxjs/toolkit';
import type { DepthSnapshot, DomSignal, DomTrendPoint } from '@features/dashboard/types';
import { initializeDashboard } from '@store/thunks/initializeDashboard';
import { setSelectedSymbol, setSelectedTimeframe, updateDepthSnapshot } from './marketSlice';

const DOM_SERIES_LIMIT = 240;
const DOM_SIGNAL_LIMIT = 20;

interface MonitorState {
  active: boolean;
  duration: string;
  domSeries: DomTrendPoint[];
  signals: DomSignal[];
}

const initialState: MonitorState = {
  active: true,
  duration: '1D',
  domSeries: [],
  signals: []
};

const toNumber = (value: unknown): number => {
  if (typeof value !== 'number') {
    return 0;
  }
  if (!Number.isFinite(value)) {
    return 0;
  }
  return value;
};

const aggregateDepth = (snapshot: DepthSnapshot | null | undefined) => {
  if (!snapshot) {
    return { bids: 0, asks: 0, timestamp: Date.now() };
  }
  const bids = (snapshot.bids ?? []).reduce((acc, entry) => acc + toNumber(entry.size), 0);
  const asks = (snapshot.asks ?? []).reduce((acc, entry) => acc + toNumber(entry.size), 0);
  const timestamp = snapshot.updatedAt ? Date.parse(snapshot.updatedAt) || Date.now() : Date.now();
  return { bids, asks, timestamp };
};

const formatSignalText = (type: DomSignal['type']): string => {
  return type === 'buy' ? '多头动能增强' : '空头动能增强';
};

const ingestSnapshot = (state: MonitorState, snapshot: DepthSnapshot | null | undefined) => {
  if (!state.active) {
    return;
  }
  const { bids, asks, timestamp } = aggregateDepth(snapshot);
  const total = bids + asks;

  if (total === 0 && state.domSeries.length === 0) {
    return;
  }

  const imbalanceRatio = total > 0 ? (bids - asks) / total : 0;
  const previous = state.domSeries[state.domSeries.length - 1];
  if (previous && timestamp <= previous.timestamp) {
    return;
  }
  const momentum = previous ? imbalanceRatio - previous.imbalanceRatio : 0;
  const nextPoint: DomTrendPoint = {
    timestamp,
    imbalanceRatio,
    momentum
  };

  state.domSeries.push(nextPoint);
  if (state.domSeries.length > DOM_SERIES_LIMIT) {
    state.domSeries.shift();
  }

  const strength = Math.abs(imbalanceRatio);
  const momentumAbs = Math.abs(momentum);
  if (strength > 0.12 && momentumAbs > 0.04) {
    const type: DomSignal['type'] = momentum >= 0 ? 'buy' : 'sell';
    const lastSignal = state.signals[state.signals.length - 1];
    if (!lastSignal || lastSignal.type !== type || timestamp - lastSignal.timestamp > 15000) {
      state.signals.push({
        id: `${timestamp}-${type}`,
        timestamp,
        type,
        strength,
        momentum: momentumAbs,
        text: formatSignalText(type)
      });
      if (state.signals.length > DOM_SIGNAL_LIMIT) {
        state.signals.shift();
      }
    }
  }
};

const monitorSlice = createSlice({
  name: 'monitor',
  initialState,
  reducers: {
    setMonitorActive(state, action: PayloadAction<boolean>) {
      state.active = action.payload;
      state.domSeries = [];
      state.signals = [];
    },
    setMonitorDuration(state, action: PayloadAction<string>) {
      state.duration = action.payload;
    },
    resetMonitorState(state) {
      state.domSeries = [];
      state.signals = [];
    }
  },
  extraReducers: (builder) => {
    builder
      .addCase(initializeDashboard.fulfilled, (state, action) => {
        state.active = true;
        state.domSeries = [];
        state.signals = [];
        ingestSnapshot(state, action.payload.snapshot.depth);
      })
      .addCase(setSelectedSymbol, (state) => {
        state.domSeries = [];
        state.signals = [];
      })
      .addCase(setSelectedTimeframe, (state) => {
        state.domSeries = [];
        state.signals = [];
      })
      .addCase(updateDepthSnapshot, (state, action) => {
        ingestSnapshot(state, action.payload);
      });
  }
});

export const { setMonitorActive, setMonitorDuration, resetMonitorState } = monitorSlice.actions;

export default monitorSlice.reducer;
