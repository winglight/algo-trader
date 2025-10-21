import { createSlice, PayloadAction } from '@reduxjs/toolkit';
import type { SessionUser } from '@services/authApi';
import { initializeDashboard } from '@store/thunks/initializeDashboard';
import { loadStoredSession, loginWithCredentials } from '@store/thunks/auth';

type AuthStatus = 'idle' | 'loading' | 'authenticated' | 'unauthenticated';

interface AuthState {
  status: AuthStatus;
  user: SessionUser | null;
  token: string | null;
  error?: string;
  showLoginDialog: boolean;
}

const initialState: AuthState = {
  status: 'idle',
  user: null,
  token: null,
  showLoginDialog: false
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
      state.error = undefined;
      state.showLoginDialog = true;
    },
    openLoginDialog(state) {
      state.showLoginDialog = true;
      state.error = undefined;
    },
    closeLoginDialog(state) {
      if (state.status === 'authenticated') {
        state.showLoginDialog = false;
      }
    }
  },
  extraReducers: (builder) => {
    builder
      .addCase(loadStoredSession.pending, (state) => {
        state.status = 'loading';
        state.error = undefined;
      })
      .addCase(loadStoredSession.fulfilled, (state, action) => {
        state.status = 'authenticated';
        state.token = action.payload.token;
        state.user = action.payload.user;
        state.showLoginDialog = false;
        state.error = undefined;
      })
      .addCase(loadStoredSession.rejected, (state, action) => {
        state.status = 'unauthenticated';
        state.token = null;
        state.user = null;
        state.error = action.payload ?? action.error.message;
        state.showLoginDialog = true;
      })
      .addCase(loginWithCredentials.pending, (state) => {
        state.status = 'loading';
        state.error = undefined;
        state.showLoginDialog = true;
      })
      .addCase(loginWithCredentials.fulfilled, (state, action) => {
        state.status = 'authenticated';
        state.token = action.payload.token;
        state.user = action.payload.user;
        state.error = undefined;
        state.showLoginDialog = false;
      })
      .addCase(loginWithCredentials.rejected, (state, action) => {
        state.status = 'unauthenticated';
        state.token = null;
        state.user = null;
        state.error = action.payload ?? action.error.message;
        state.showLoginDialog = true;
      })
      .addCase(initializeDashboard.pending, (state) => {
        state.status = 'loading';
        state.error = undefined;
      })
      .addCase(initializeDashboard.fulfilled, (state, action) => {
        state.status = 'authenticated';
        state.user = action.payload.user;
      })
      .addCase(initializeDashboard.rejected, (state, action) => {
        state.error = action.error.message;

        const message = action.error.message ?? '';
        const requiresLogin =
          !state.token ||
          message.includes('请先登录') ||
          message.includes('登录状态已过期');

        if (requiresLogin) {
          state.status = 'unauthenticated';
          state.token = null;
          state.user = null;
          state.showLoginDialog = true;
        } else {
          state.status = 'authenticated';
        }
      });
  }
});

export const { setToken, logout, openLoginDialog, closeLoginDialog } = authSlice.actions;

export default authSlice.reducer;
