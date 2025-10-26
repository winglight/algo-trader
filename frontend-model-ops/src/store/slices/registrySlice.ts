import { createSlice, PayloadAction } from '@reduxjs/toolkit';

export interface ModelRegistryEntry {
  id: string;
  name: string;
  version: string;
  owner: string;
  status: 'active' | 'retired' | 'beta';
}

export interface RegistryState {
  entries: ModelRegistryEntry[];
  lastRefreshed: string | null;
}

const initialState: RegistryState = {
  entries: [],
  lastRefreshed: null
};

const registrySlice = createSlice({
  name: 'registry',
  initialState,
  reducers: {
    setRegistry(state, action: PayloadAction<ModelRegistryEntry[]>) {
      state.entries = action.payload;
      state.lastRefreshed = new Date().toISOString();
    },
    upsertEntry(state, action: PayloadAction<ModelRegistryEntry>) {
      const idx = state.entries.findIndex((entry) => entry.id === action.payload.id);
      if (idx >= 0) {
        state.entries[idx] = action.payload;
      } else {
        state.entries.push(action.payload);
      }
    }
  }
});

export const { setRegistry, upsertEntry } = registrySlice.actions;

export const selectRegistry = (state: { registry: RegistryState }) => state.registry.entries;
export const selectLastRegistryRefresh = (state: { registry: RegistryState }) => state.registry.lastRefreshed;

// Placeholder selector for future LLM tool integration.
export const selectLLMRegistryAnnotations = () => [];

export default registrySlice.reducer;
