import { createSlice, PayloadAction } from '@reduxjs/toolkit';

export interface SessionInfo {
  id: string;
  displayName: string;
  role: string;
  expiresAt: string;
}

export interface AuthState {
  session: SessionInfo | null;
  status: 'idle' | 'loading' | 'authenticated' | 'expired';
}

const initialState: AuthState = {
  session: null,
  status: 'idle'
};

const authSlice = createSlice({
  name: 'auth',
  initialState,
  reducers: {
    setSession(state, action: PayloadAction<SessionInfo>) {
      state.session = action.payload;
      state.status = 'authenticated';
    },
    clearSession(state) {
      state.session = null;
      state.status = 'expired';
    },
    setStatus(state, action: PayloadAction<AuthState['status']>) {
      state.status = action.payload;
    }
  }
});

export const { setSession, clearSession, setStatus } = authSlice.actions;

export const selectIsAuthenticated = (state: { auth: AuthState }) => state.auth.status === 'authenticated';
export const selectSession = (state: { auth: AuthState }) => state.auth.session;

// Placeholder selector for future LLM tool integration.
export const selectActiveLLMAgent = () => null;

export default authSlice.reducer;
