import { useEffect, useRef } from 'react';
import { useLocation } from 'react-router-dom';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import { initializeDashboard } from '@store/thunks/initializeDashboard';
import {
  loadStoredSession,
  loginWithCredentials,
  persistAccessToken,
  readAutoLoginPreference,
  readStoredCredentials,
} from '@store/thunks/auth';
import { closeLoginDialog, openLoginDialog } from '@store/slices/authSlice';
import LoginDialog from './LoginDialog';

const shouldSkipAuthOverlay = (): boolean => {
  const globalFlags = globalThis as typeof globalThis & { __ALGOTRADER_SKIP_AUTH__?: boolean };
  return globalFlags.__ALGOTRADER_SKIP_AUTH__ === true;
};

function AuthOverlay() {
  const dispatch = useAppDispatch();
  const { showLoginDialog, status, error, token } = useAppSelector((state) => state.auth);
  const skipAuthOverlay = shouldSkipAuthOverlay();
  const location = useLocation();
  const isOptimizerRoute = location.pathname.startsWith('/optimizer');
  const autoLoginAttemptedRef = useRef(false);

  useEffect(() => {
    if (skipAuthOverlay) {
      return;
    }
    if (typeof window === 'undefined') {
      dispatch(openLoginDialog());
      return;
    }
    void (async () => {
      const result = await dispatch(loadStoredSession());
      if (loadStoredSession.fulfilled.match(result) && !isOptimizerRoute) {
        await dispatch(initializeDashboard());
      }
    })();
  }, [dispatch, skipAuthOverlay, isOptimizerRoute]);

  const previousTokenRef = useRef<string | null>(null);

  useEffect(() => {
    if (!showLoginDialog) {
      autoLoginAttemptedRef.current = false;
      return;
    }

    if (status === 'loading' || autoLoginAttemptedRef.current) {
      return;
    }

    const autoLoginEnabled = readAutoLoginPreference();
    if (!autoLoginEnabled) {
      return;
    }

    const storedCredentials = readStoredCredentials();
    if (!storedCredentials) {
      return;
    }

    autoLoginAttemptedRef.current = true;
    // Automatically retry login when the dialog opens and the user opted-in previously.
    void dispatch(loginWithCredentials({ ...storedCredentials, autoLogin: true }));
  }, [dispatch, showLoginDialog, status]);

  useEffect(() => {
    const previousToken = previousTokenRef.current;
    if (previousToken && !token) {
      persistAccessToken(null);
    }
    previousTokenRef.current = token;
  }, [token]);

  const handleSubmit = (credentials: { username: string; password: string; autoLogin: boolean }) => {
    void (async () => {
      const result = await dispatch(loginWithCredentials(credentials));
      if (loginWithCredentials.fulfilled.match(result)) {
        dispatch(closeLoginDialog());
        if (!isOptimizerRoute) {
          await dispatch(initializeDashboard());
        }
      }
    })();
  };

  if (skipAuthOverlay) {
    return null;
  }

  return (
    <LoginDialog open={showLoginDialog} loading={status === 'loading'} error={error} onSubmit={handleSubmit} />
  );
}

export default AuthOverlay;
