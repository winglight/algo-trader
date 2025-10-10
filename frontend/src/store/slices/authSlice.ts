import { createSlice, PayloadAction } from '@reduxjs/toolkit';
import type { SessionUser } from '@services/mockApi';
import { initializeDashboard } from '@store/thunks/initializeDashboard';

type AuthStatus = 'idle' | 'loading' | 'authenticated' | 'unauthenticated';

interface AuthState {
  status: AuthStatus;
  user: SessionUser | null;
  token: string | null;
  error?: string;
}

const initialState: AuthState = {
  status: 'idle',
  user: null,
  token: null
};

const authSlice = createSlice({
  name: 'auth',
  initialState,
  reducers: {
    setToken(state, action: PayloadAction<string | null>) {
      state.token = action.payload;
    },
    logout(state) {
      state.status = 'unauthenticated';
      state.user = null;
      state.token = null;
    }
  },
  extraReducers: (builder) => {
    builder
      .addCase(initializeDashboard.pending, (state) => {
        state.status = 'loading';
        state.error = undefined;
      })
      .addCase(initializeDashboard.fulfilled, (state, action) => {
        state.status = 'authenticated';
        state.user = action.payload.user;
      })
      .addCase(initializeDashboard.rejected, (state, action) => {
        state.status = 'unauthenticated';
        state.error = action.error.message;
      });
  }
});

export const { setToken, logout } = authSlice.actions;

export default authSlice.reducer;
