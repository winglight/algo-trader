import { useEffect, useRef } from 'react';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import { loadOptimizerJobs } from '@store/thunks/optimizer';
import { OptimizerRealtimeClient } from '@services/optimizerRealtime';
import isDemoModeEnabled from '@utils/demoMode';
import { isPublicSessionToken } from '@store/publicSession';

export function useOptimizerJobsSync() {
  const dispatch = useAppDispatch();
  const token = useAppSelector((state) => state.auth.token);
  const status = useAppSelector((state) => state.optimizer.status);
  const publicSession = isPublicSessionToken(token);
  const demoMode = isDemoModeEnabled() || publicSession;
  const realtimeRef = useRef<OptimizerRealtimeClient | null>(null);

  useEffect(() => {
    if ((token || demoMode) && status === 'idle') {
      void dispatch(loadOptimizerJobs());
    }
  }, [demoMode, dispatch, status, token]);

  useEffect(() => {
    if (demoMode || !token) {
      if (realtimeRef.current) {
        void realtimeRef.current.disconnect();
        realtimeRef.current = null;
      }
      return;
    }

    const client = new OptimizerRealtimeClient({
      dispatch
    });
    realtimeRef.current = client;
    void client.connect();

    return () => {
      realtimeRef.current = null;
      void client.disconnect();
    };
  }, [demoMode, dispatch, token]);
}

export default useOptimizerJobsSync;
