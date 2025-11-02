import { createSlice, type PayloadAction } from '@reduxjs/toolkit';

interface AuthState {
  token: string | null;
}

const readStoredToken = (): string | null => {
  try {
    const key = 'algo-trader:access-token';
    const value = typeof window !== 'undefined' ? window.localStorage.getItem(key) : null;
    if (value && value.trim()) {
      return value;
    }
  } catch {}

  const env = (import.meta as unknown as { env?: Record<string, string | undefined> }).env ?? {};
  const envCandidates = [
    env.VITE_BACKTEST_ACCESS_TOKEN,
    env.VITE_PUBLIC_ACCESS_TOKEN,
    env.VITE_ACCESS_TOKEN,
    env.VITE_TOKEN
  ];
  for (const candidate of envCandidates) {
    if (candidate && candidate.trim()) {
      return candidate.trim();
    }
  }

  try {
    if (typeof document !== 'undefined') {
      const el = document.querySelector('meta[name="algo-trader:access-token"]');
      const content = el?.getAttribute('content');
      if (content && content.trim()) {
        return content.trim();
      }
    }
  } catch {}
  return null;
};

const initialState: AuthState = {
  token: readStoredToken()
};

const authSlice = createSlice({
  name: 'auth',
  initialState,
  reducers: {
    setToken(state, action: PayloadAction<string | null>) {
      state.token = action.payload;
      try {
        const key = 'algo-trader:access-token';
        if (action.payload) {
          window.localStorage.setItem(key, action.payload);
        } else {
          window.localStorage.removeItem(key);
        }
      } catch {}
    }
  }
});

export const { setToken } = authSlice.actions;
export default authSlice.reducer;