import { createSlice, PayloadAction } from '@reduxjs/toolkit';
import { initializeDashboard } from '@store/thunks/initializeDashboard';
import { createPublicSession, type SessionUser } from '@store/publicSession';

type AuthStatus = 'loading' | 'authenticated';

interface AuthState {
  status: AuthStatus;
  user: SessionUser;
  token: string;
}

const createDefaultSession = (): { user: SessionUser; token: string } => {
  const session = createPublicSession();
  return { user: session.user, token: session.token };
};

const applyPublicSession = (state: AuthState) => {
  const session = createDefaultSession();
  state.status = 'authenticated';
  state.user = session.user;
  state.token = session.token;
};

const initialSession = createDefaultSession();

const initialState: AuthState = {
  status: 'authenticated',
  user: initialSession.user,
  token: initialSession.token
};

const authSlice = createSlice({
  name: 'auth',
  initialState,
  reducers: {
    setToken(state, action: PayloadAction<string | null>) {
      state.token = action.payload ?? state.token;
    },
    logout(state) {
      applyPublicSession(state);
    },
    refreshPublicSession(state) {
      applyPublicSession(state);
    }
  },
  extraReducers: (builder) => {
    builder
      .addCase(initializeDashboard.pending, (state) => {
        state.status = 'loading';
      })
      .addCase(initializeDashboard.fulfilled, (state, action) => {
        state.status = 'authenticated';
        state.user = action.payload.user;
      })
      .addCase(initializeDashboard.rejected, (state) => {
        applyPublicSession(state);
      });
  }
});

export const { setToken, logout, refreshPublicSession } = authSlice.actions;

export default authSlice.reducer;
