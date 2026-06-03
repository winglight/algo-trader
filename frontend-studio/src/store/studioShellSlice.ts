import { createSlice, type PayloadAction } from '@reduxjs/toolkit';

type StudioView = 'workspace' | 'workflow-market' | 'spec-market' | 'research' | 'releases' | 'runtime' | 'agents' | 'backtests';

interface StudioShellState {
  activeView: StudioView;
}

const initialState: StudioShellState = {
  activeView: 'workspace'
};

const studioShellSlice = createSlice({
  name: 'studioShell',
  initialState,
  reducers: {
    setActiveView(state, action: PayloadAction<StudioView>) {
      state.activeView = action.payload;
    }
  }
});

export const { setActiveView } = studioShellSlice.actions;
export const studioShellReducer = studioShellSlice.reducer;
export type { StudioView };
