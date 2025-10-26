import { createSlice, PayloadAction } from '@reduxjs/toolkit';

export interface StreamEvent {
  id: string;
  channel: string;
  payload: unknown;
  receivedAt: string;
}

export interface EventsState {
  buffer: Record<string, StreamEvent[]>;
}

const initialState: EventsState = {
  buffer: {}
};

const eventsSlice = createSlice({
  name: 'events',
  initialState,
  reducers: {
    appendEvent(state, action: PayloadAction<StreamEvent>) {
      const { channel } = action.payload;
      if (!state.buffer[channel]) {
        state.buffer[channel] = [];
      }
      state.buffer[channel] = [action.payload, ...state.buffer[channel]].slice(0, 100);
    },
    clearChannel(state, action: PayloadAction<string>) {
      delete state.buffer[action.payload];
    },
    reset(state) {
      state.buffer = {};
    }
  }
});

export const { appendEvent, clearChannel, reset } = eventsSlice.actions;

export const selectChannelEvents = (channel: string) =>
  (state: { events: EventsState }) => state.events.buffer[channel] ?? [];

// Placeholder selector for future LLM tool integration.
export const selectLLMEventHighlights = () => [];

export default eventsSlice.reducer;
