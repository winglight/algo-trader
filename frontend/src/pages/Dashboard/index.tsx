import { useCallback, useEffect, useRef, useState } from 'react';
import ModelFusionCard from './components/ModelFusionCard';
import NewsSentimentSummary from './components/NewsSentimentSummary';
import {
  fetchModelOpsOverview,
  fetchNewsOverview,
  type ModelOpsOverviewPayload,
  type NewsOverviewPayload
} from '@services/integration';
import styles from './DashboardOverview.module.css';

interface DashboardOverviewProps {
  token: string | null;
}

interface OverviewState<T> {
  data: T | null;
  loading: boolean;
  error: string | null;
}

const createInitialState = <T,>(): OverviewState<T> => ({
  data: null,
  loading: false,
  error: null
});

function DashboardOverview({ token }: DashboardOverviewProps) {
  const latestTokenRef = useRef<string | null>(token);
  const [modelOpsState, setModelOpsState] = useState<OverviewState<ModelOpsOverviewPayload>>(createInitialState);
  const [newsState, setNewsState] = useState<OverviewState<NewsOverviewPayload>>(createInitialState);

  useEffect(() => {
    latestTokenRef.current = token;
  }, [token]);

  const loadModelOps = useCallback(async () => {
    const currentToken = latestTokenRef.current;
    if (!currentToken) {
      setModelOpsState(createInitialState);
      return;
    }
    setModelOpsState((previous) => ({ ...previous, loading: true, error: null }));
    try {
      const payload = await fetchModelOpsOverview(currentToken);
      if (latestTokenRef.current !== currentToken) {
        return;
      }
      setModelOpsState({ data: payload, loading: false, error: null });
    } catch (error) {
      if (latestTokenRef.current !== currentToken) {
        return;
      }
      const message = error instanceof Error ? error.message : '加载模型概览失败';
      setModelOpsState((previous) => ({ ...previous, loading: false, error: message }));
    }
  }, []);

  const loadNewsOverview = useCallback(async () => {
    const currentToken = latestTokenRef.current;
    if (!currentToken) {
      setNewsState(createInitialState);
      return;
    }
    setNewsState((previous) => ({ ...previous, loading: true, error: null }));
    try {
      const payload = await fetchNewsOverview(currentToken);
      if (latestTokenRef.current !== currentToken) {
        return;
      }
      setNewsState({ data: payload, loading: false, error: null });
    } catch (error) {
      if (latestTokenRef.current !== currentToken) {
        return;
      }
      const message = error instanceof Error ? error.message : '加载新闻摘要失败';
      setNewsState((previous) => ({ ...previous, loading: false, error: message }));
    }
  }, []);

  useEffect(() => {
    if (!token) {
      setModelOpsState(createInitialState);
      setNewsState(createInitialState);
      return;
    }
    let cancelled = false;
    const run = async () => {
      if (cancelled) {
        return;
      }
      await Promise.all([loadModelOps(), loadNewsOverview()]);
    };
    void run();
    return () => {
      cancelled = true;
    };
  }, [token, loadModelOps, loadNewsOverview]);

  if (!token) {
    return null;
  }

  return (
    <div className={styles.container}>
      <ModelFusionCard
        data={modelOpsState.data}
        loading={modelOpsState.loading}
        error={modelOpsState.error}
        onRetry={loadModelOps}
      />
      <NewsSentimentSummary
        data={newsState.data}
        loading={newsState.loading}
        error={newsState.error}
        onRetry={loadNewsOverview}
      />
    </div>
  );
}

export default DashboardOverview;
