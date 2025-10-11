import { useEffect, useMemo, useRef } from 'react';
import { useStore } from 'react-redux';
import LoadingIndicator from '@components/layout/LoadingIndicator';
import RouteError from '@components/layout/RouteError';
import StrategyDetailPanel from '@features/strategies/components/StrategyDetailPanel';
import StrategyListCard from '@features/strategies/components/StrategyListCard';
import { StrategyRealtimeClient } from '@services/strategyRealtime';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import type { RootState } from '@store/index';
import {
  loadStrategies,
  loadStrategyMetrics,
  loadStrategyPerformance,
  startStrategy,
  stopStrategy
} from '@store/thunks/strategies';
import { selectStrategy } from '@store/slices/strategiesSlice';
import PageHeader from './components/PageHeader';
import styles from './PageLayout.module.css';

function StrategiesPage() {
  const dispatch = useAppDispatch();
  const store = useStore<RootState>();

  const strategies = useAppSelector((state) => state.strategies.items);
  const status = useAppSelector((state) => state.strategies.status);
  const error = useAppSelector((state) => state.strategies.error);
  const selectedId = useAppSelector((state) => state.strategies.selectedId);
  const metricsMap = useAppSelector((state) => state.strategies.metrics);
  const performanceMap = useAppSelector((state) => state.strategies.performance);
  const operations = useAppSelector((state) => state.strategies.operations);
  const fallbackMode = useAppSelector((state) => state.strategies.fallbackMode);
  const token = useAppSelector((state) => state.auth.token);

  const realtimeRef = useRef<StrategyRealtimeClient | null>(null);

  useEffect(() => {
    if (status === 'idle' && token) {
      void dispatch(loadStrategies());
    }
  }, [dispatch, status, token]);

  useEffect(() => {
    if (strategies.length > 0 && !selectedId) {
      dispatch(selectStrategy(strategies[0].id));
    }
  }, [dispatch, selectedId, strategies]);

  useEffect(() => {
    if (!selectedId || !token) {
      return;
    }
    void dispatch(loadStrategyPerformance({ strategyId: selectedId, period: 'day', page: 1, pageSize: 50 }));
    void dispatch(loadStrategyMetrics({ strategyId: selectedId }));
  }, [dispatch, selectedId, token]);

  useEffect(() => {
    if (!token) {
      return;
    }
    const client = new StrategyRealtimeClient({
      dispatch,
      tokenProvider: () => store.getState().auth.token,
      stateProvider: () => store.getState()
    });
    realtimeRef.current = client;
    void client.connect();
    return () => {
      realtimeRef.current = null;
      void client.disconnect();
    };
  }, [dispatch, store, token]);

  const selectedStrategy = useMemo(
    () => strategies.find((strategy) => strategy.id === selectedId) ?? null,
    [strategies, selectedId]
  );

  const selectedMetrics = selectedId
    ? metricsMap[selectedId] ?? selectedStrategy?.metricsSnapshot ?? null
    : null;
  const selectedPerformance = selectedId
    ? performanceMap[selectedId] ?? selectedStrategy?.performanceSnapshot ?? null
    : null;

  if ((status === 'loading' && strategies.length === 0) || (status === 'idle' && !token)) {
    return <LoadingIndicator message="正在加载策略数据..." />;
  }

  if (status === 'failed') {
    return <RouteError status={500} message={error ?? '加载策略数据失败'} />;
  }

  return (
    <div className={styles.page}>
      <PageHeader
        title="策略管理中心"
        description="集中管理策略启停、参数与实时运行指标，支持回退轮询模式监控。"
        actions={[
          {
            label: '刷新列表',
            variant: 'primary',
            onClick: () => {
              void dispatch(loadStrategies());
            }
          },
          {
            label: '重新加载指标',
            variant: 'outline',
            disabled: !selectedId,
            onClick: () => {
              if (!selectedId) {
                return;
              }
              void dispatch(loadStrategyPerformance({ strategyId: selectedId, period: 'day', page: 1, pageSize: 50 }));
              void dispatch(loadStrategyMetrics({ strategyId: selectedId }));
            }
          }
        ]}
      />
      <div className={styles.gridTwoColumn}>
        <StrategyListCard
          strategies={strategies}
          selectedId={selectedId}
          operations={operations}
          onSelect={(id) => dispatch(selectStrategy(id))}
          onStart={(id) => {
            void dispatch(startStrategy({ strategyId: id }));
          }}
          onStop={(id) => {
            void dispatch(stopStrategy({ strategyId: id }));
          }}
        />
        <StrategyDetailPanel
          strategy={selectedStrategy}
          metrics={selectedMetrics}
          performance={selectedPerformance}
          fallbackMode={fallbackMode}
        />
      </div>
    </div>
  );
}

export default StrategiesPage;
