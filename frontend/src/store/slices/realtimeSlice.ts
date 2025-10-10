import { createSlice, PayloadAction } from '@reduxjs/toolkit';

type ConnectionStatus = 'disconnected' | 'connecting' | 'connected';

interface RealtimeState {
  status: ConnectionStatus;
  lastHeartbeat?: string;
  latencyMs?: number;
  subscriptions: string[];
}

const initialState: RealtimeState = {
  status: 'disconnected',
  subscriptions: []
};

const realtimeSlice = createSlice({
  name: 'realtime',
  initialState,
  reducers: {
    setConnectionStatus(state, action: PayloadAction<ConnectionStatus>) {
      state.status = action.payload;
    },
    setHeartbeat(state, action: PayloadAction<{ timestamp: string; latencyMs?: number }>) {
      state.lastHeartbeat = action.payload.timestamp;
      state.latencyMs = action.payload.latencyMs;
    },
    setSubscriptions(state, action: PayloadAction<string[]>) {
      state.subscriptions = action.payload;
    }
  }
});

export const { setConnectionStatus, setHeartbeat, setSubscriptions } = realtimeSlice.actions;

export default realtimeSlice.reducer;
