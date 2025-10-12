import { createAsyncThunk } from '@reduxjs/toolkit';
import { fetchCurrentUser, login, AuthApiError, SessionUser } from '@services/authApi';
import type { RootState } from '@store/index';

const ACCESS_TOKEN_KEY = 'algoTrader.accessToken';

export const persistAccessToken = (token: string | null) => {
  if (typeof window === 'undefined') {
    return;
  }
  if (!token) {
    window.localStorage.removeItem(ACCESS_TOKEN_KEY);
    return;
  }
  window.localStorage.setItem(ACCESS_TOKEN_KEY, token);
};

export const readPersistedToken = (): string | null => {
  if (typeof window === 'undefined') {
    return null;
  }
  const token = window.localStorage.getItem(ACCESS_TOKEN_KEY);
  return token && token.length > 0 ? token : null;
};

interface AuthPayload {
  token: string;
  user: SessionUser;
}

export const loadStoredSession = createAsyncThunk<AuthPayload, void, { rejectValue: string }>(
  'auth/loadStoredSession',
  async (_, thunkAPI) => {
    const token = readPersistedToken();
    if (!token) {
      return thunkAPI.rejectWithValue('未检测到登录信息，请先登录。');
    }
    try {
      const user = await fetchCurrentUser(token);
      return { token, user };
    } catch (error) {
      persistAccessToken(null);
      const message =
        error instanceof AuthApiError ? error.message : '读取登录状态失败，请重新登录。';
      return thunkAPI.rejectWithValue(message);
    }
  }
);

export const loginWithCredentials = createAsyncThunk<
  AuthPayload,
  { username: string; password: string },
  { rejectValue: string; state: RootState }
>('auth/loginWithCredentials', async ({ username, password }, thunkAPI) => {
  try {
    const { accessToken } = await login(username, password);
    persistAccessToken(accessToken);
    const user = await fetchCurrentUser(accessToken);
    return { token: accessToken, user };
  } catch (error) {
    persistAccessToken(null);
    const message = error instanceof AuthApiError ? error.message : '登录失败，请稍后再试。';
    return thunkAPI.rejectWithValue(message);
  }
});

