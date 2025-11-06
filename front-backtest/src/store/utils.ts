import type { RootState } from './index';

export const resolveAuthToken = (state: RootState): string => {
  const token = state.auth.token;
  if (!token) {
    throw new Error('BACKTEST_AUTH_REQUIRED');
  }
  return token;
};

