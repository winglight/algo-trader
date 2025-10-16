import { useEffect, useRef } from 'react';
import { useStore } from 'react-redux';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import { loadOptimizerJobs } from '@store/thunks/optimizer';
import type { RootState } from '@store/index';
import { OptimizerRealtimeClient } from '@services/optimizerRealtime';

export function useOptimizerJobsSync() {
  const dispatch = useAppDispatch();
  const store = useStore<RootState>();
  const token = useAppSelector((state) => state.auth.token);
  const status = useAppSelector((state) => state.optimizer.status);
  const realtimeRef = useRef<OptimizerRealtimeClient | null>(null);

  useEffect(() => {
    if (token && status === 'idle') {
      void dispatch(loadOptimizerJobs());
    }
  }, [dispatch, status, token]);

  useEffect(() => {
    if (!token) {
      if (realtimeRef.current) {
        void realtimeRef.current.disconnect();
        realtimeRef.current = null;
      }
      return;
    }

    const client = new OptimizerRealtimeClient({
      dispatch,
      tokenProvider: () => store.getState().auth.token
    });
    realtimeRef.current = client;
    void client.connect();

    return () => {
      realtimeRef.current = null;
      void client.disconnect();
    };
  }, [dispatch, store, token]);
}

export default useOptimizerJobsSync;
