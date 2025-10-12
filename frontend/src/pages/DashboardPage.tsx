import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useStore } from 'react-redux';
import AccountSummaryCard from '@features/dashboard/components/AccountSummaryCard';
import PositionsPanel from '@features/dashboard/components/PositionsPanel';
import OrdersPanel from '@features/dashboard/components/OrdersPanel';
import RiskRulesPanel from '@features/dashboard/components/RiskRulesPanel';
import StrategiesPanel from '@features/dashboard/components/StrategiesPanel';
import MarketMonitorPanel from '@features/dashboard/components/MarketMonitorPanel';
import LoadingIndicator from '@components/layout/LoadingIndicator';
import RouteError from '@components/layout/RouteError';
import StrategyDetailModal from '@components/modals/StrategyDetailModal';
import OrderDetailModal from '@components/modals/OrderDetailModal';
import RiskRuleDetailModal from '@components/modals/RiskRuleDetailModal';
import { AccountRealtimeClient } from '@services/accountRealtime';
import { MarketRealtimeClient } from '@services/marketRealtime';
import { RiskRealtimeClient } from '@services/riskRealtime';
import OrdersRealtimeClient from '@services/ordersRealtime';
import NotificationsRealtimeClient from '@services/notificationsRealtime';
import { StrategyRealtimeClient } from '@services/strategyRealtime';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import type { RootState } from '@store/index';
import { initializeDashboard } from '@store/thunks/initializeDashboard';
import { fetchMarketSnapshot } from '@store/thunks/fetchMarketSnapshot';
import { setSelectedSymbol, setSelectedTimeframe, updateDepthSnapshot } from '@store/slices/marketSlice';
import { fetchNotifications } from '@store/thunks/notifications';
import { refreshAccountSummary, refreshAccountPositions } from '@store/thunks/account';
import { fetchOrders, cancelOrderById } from '@store/thunks/orders';
import { loadRiskOverview } from '@store/thunks/loadRiskOverview';
import {
  loadStrategies,
  loadStrategyMetrics,
  loadStrategyPerformance,
  startStrategy,
  stopStrategy
} from '@store/thunks/strategies';
import styles from './DashboardPage.module.css';

function DashboardPage() {
  const dispatch = useAppDispatch();
  const store = useStore<RootState>();

  const accountSummary = useAppSelector((state) => state.account.summary);
  const positions = useAppSelector((state) => state.account.positions);
  const accountStatus = useAppSelector((state) => state.account.status);
  const ordersState = useAppSelector((state) => state.orders);
  const orders = ordersState.items;
  const riskRules = useAppSelector((state) => state.risk.rules);
  const strategies = useAppSelector((state) => state.strategies.items);
  const strategiesStatus = useAppSelector((state) => state.strategies.status);
  const strategyMetricsMap = useAppSelector((state) => state.strategies.metrics);
  const strategyPerformanceMap = useAppSelector((state) => state.strategies.performance);
  const strategiesFallbackMode = useAppSelector((state) => state.strategies.fallbackMode);
  const depth = useAppSelector((state) => state.market.depth);
  const symbols = useAppSelector((state) => state.market.symbols);
  const selectedSymbol = useAppSelector((state) => state.market.selectedSymbol);
  const timeframes = useAppSelector((state) => state.market.timeframes);
  const selectedTimeframe = useAppSelector((state) => state.market.selectedTimeframe);
  const kline = useAppSelector((state) => state.market.kline);
  const availability = useAppSelector((state) => state.market.availability);
  const ticker = useAppSelector((state) => state.market.ticker);
  const fallbackMode = useAppSelector((state) => state.market.fallbackMode);
  const marketStatus = useAppSelector((state) => state.market.status);
  const marketError = useAppSelector((state) => state.market.error);
  const notificationsState = useAppSelector((state) => state.notifications);
  const notificationsStatus = notificationsState.status;
  const token = useAppSelector((state) => state.auth.token);

  const ordersReady = ordersState.status === 'succeeded' || ordersState.status === 'loading';
  const notificationsReady = notificationsStatus === 'succeeded' || notificationsStatus === 'loading';

  const marketRealtimeRef = useRef<MarketRealtimeClient | null>(null);
  const riskRealtimeRef = useRef<RiskRealtimeClient | null>(null);
  const ordersRealtimeRef = useRef<OrdersRealtimeClient | null>(null);
  const notificationsRealtimeRef = useRef<NotificationsRealtimeClient | null>(null);
  const strategyRealtimeRef = useRef<StrategyRealtimeClient | null>(null);

  const [monitorActive, setMonitorActive] = useState(true);
  const [selectedOrder, setSelectedOrder] = useState<typeof orders[number] | null>(null);
  const [selectedRiskRule, setSelectedRiskRule] = useState<typeof riskRules[number] | null>(null);
  const [strategyModalOpen, setStrategyModalOpen] = useState(false);
  const [strategyDetailId, setStrategyDetailId] = useState<string | null>(null);

  useEffect(() => {
    if (accountStatus === 'idle' && token) {
      void dispatch(initializeDashboard());
    }
  }, [accountStatus, dispatch, token]);

  useEffect(() => {
    if (accountStatus !== 'succeeded' || marketStatus !== 'succeeded' || !token) {
      return;
    }
    const realtime = new AccountRealtimeClient({
      dispatch,
      tokenProvider: () => store.getState().auth.token
    });
    void realtime.connect();
    return () => {
      void realtime.disconnect();
    };
  }, [accountStatus, marketStatus, dispatch, store, token]);

  useEffect(() => {
    if (marketStatus !== 'succeeded' || !token || !monitorActive) {
      if (marketRealtimeRef.current) {
        void marketRealtimeRef.current.disconnect();
        marketRealtimeRef.current = null;
      }
      return;
    }
    const client = new MarketRealtimeClient({
      dispatch,
      tokenProvider: () => store.getState().auth.token,
      symbolProvider: () => store.getState().market.selectedSymbol ?? null,
      timeframeProvider: () => store.getState().market.selectedTimeframe ?? null
    });
    marketRealtimeRef.current = client;
    void client.connect();
    return () => {
      marketRealtimeRef.current = null;
      void client.disconnect();
    };
  }, [dispatch, marketStatus, monitorActive, store, token]);

  useEffect(() => {
    if (accountStatus !== 'succeeded' || !token) {
      return;
    }
    const client = new RiskRealtimeClient({
      dispatch,
      tokenProvider: () => store.getState().auth.token
    });
    riskRealtimeRef.current = client;
    void client.connect();
    return () => {
      riskRealtimeRef.current = null;
      void client.disconnect();
    };
  }, [accountStatus, dispatch, store, token]);

  useEffect(() => {
    if (!token || !ordersReady) {
      if (ordersRealtimeRef.current) {
        void ordersRealtimeRef.current.disconnect();
        ordersRealtimeRef.current = null;
      }
      return;
    }
    if (ordersRealtimeRef.current) {
      return;
    }
    const client = new OrdersRealtimeClient({
      dispatch,
      tokenProvider: () => store.getState().auth.token
    });
    ordersRealtimeRef.current = client;
    void client.connect();
    return () => {
      void client.disconnect();
      if (ordersRealtimeRef.current === client) {
        ordersRealtimeRef.current = null;
      }
    };
  }, [dispatch, ordersReady, store, token]);

  useEffect(() => {
    if (!token || !notificationsReady) {
      if (notificationsRealtimeRef.current) {
        void notificationsRealtimeRef.current.disconnect();
        notificationsRealtimeRef.current = null;
      }
      return;
    }
    if (notificationsRealtimeRef.current) {
      return;
    }
    const client = new NotificationsRealtimeClient({
      dispatch,
      tokenProvider: () => store.getState().auth.token
    });
    notificationsRealtimeRef.current = client;
    void client.connect();
    return () => {
      void client.disconnect();
      if (notificationsRealtimeRef.current === client) {
        notificationsRealtimeRef.current = null;
      }
    };
  }, [dispatch, notificationsReady, store, token]);

  useEffect(() => {
    if (!token) {
      if (strategyRealtimeRef.current) {
        void strategyRealtimeRef.current.disconnect();
        strategyRealtimeRef.current = null;
      }
      return;
    }

    if (strategyRealtimeRef.current || strategiesStatus === 'loading') {
      return;
    }

    const client = new StrategyRealtimeClient({
      dispatch,
      tokenProvider: () => store.getState().auth.token,
      stateProvider: () => store.getState()
    });
    strategyRealtimeRef.current = client;
    void client.connect();

    return () => {
      void client.disconnect();
      if (strategyRealtimeRef.current === client) {
        strategyRealtimeRef.current = null;
      }
    };
  }, [dispatch, store, strategiesStatus, token]);

  useEffect(() => {
    if (!monitorActive || !selectedSymbol || !selectedTimeframe || !token) {
      return;
    }
    void dispatch(fetchMarketSnapshot({ symbol: selectedSymbol, timeframe: selectedTimeframe }));
  }, [dispatch, monitorActive, selectedSymbol, selectedTimeframe, token]);

  useEffect(() => {
    if (notificationsStatus === 'idle' && token) {
      void dispatch(fetchNotifications({ limit: 30 }));
    }
  }, [dispatch, notificationsStatus, token]);

  const handleSelectSymbol = useCallback(
    (symbol: string) => {
      setMonitorActive(true);

      if (symbol === selectedSymbol) {
        if (selectedTimeframe) {
          void dispatch(
            fetchMarketSnapshot({ symbol, timeframe: selectedTimeframe, refreshAvailability: true })
          );
        }
      } else {
        dispatch(
          updateDepthSnapshot({
            symbol,
            bids: [],
            asks: [],
            midPrice: null,
            spread: null,
            updatedAt: new Date().toISOString()
          })
        );
        dispatch(setSelectedSymbol(symbol));
      }
    },
    [dispatch, selectedSymbol, selectedTimeframe]
  );

  const handleTimeframeChange = useCallback(
    (timeframe: string) => {
      setMonitorActive(true);
      if (selectedSymbol) {
        void dispatch(
          fetchMarketSnapshot({ symbol: selectedSymbol, timeframe, refreshAvailability: true })
        );
      }

      if (timeframe !== selectedTimeframe) {
        dispatch(setSelectedTimeframe(timeframe));
      }
    },
    [dispatch, selectedSymbol, selectedTimeframe]
  );

  const handleToggleMonitor = useCallback(() => {
    setMonitorActive((previous) => {
      const next = !previous;
      if (!previous && selectedSymbol && selectedTimeframe) {
        void dispatch(
          fetchMarketSnapshot({
            symbol: selectedSymbol,
            timeframe: selectedTimeframe,
            refreshAvailability: true
          })
        );
      }
      return next;
    });
  }, [dispatch, selectedSymbol, selectedTimeframe]);

  const handleRefreshMonitor = useCallback(() => {
    if (!selectedSymbol || !selectedTimeframe) {
      return;
    }
    void dispatch(
      fetchMarketSnapshot({ symbol: selectedSymbol, timeframe: selectedTimeframe, refreshAvailability: true })
    );
  }, [dispatch, selectedSymbol, selectedTimeframe]);

  const handleRefreshAccount = useCallback(() => {
    void dispatch(refreshAccountSummary());
  }, [dispatch]);

  const handleRefreshPositions = useCallback(() => {
    void dispatch(refreshAccountPositions());
  }, [dispatch]);

  const handleRefreshOrders = useCallback(() => {
    void dispatch(fetchOrders({ page: ordersState.page }));
  }, [dispatch, ordersState.page]);

  const handleCancelOrder = useCallback(
    (order: typeof orders[number]) => {
      void dispatch(cancelOrderById({ id: order.id }));
    },
    [dispatch]
  );

  const handleRefreshRiskRules = useCallback(() => {
    void dispatch(loadRiskOverview());
  }, [dispatch]);

  const handleInspectStrategy = useCallback(
    (strategy: typeof strategies[number]) => {
      setStrategyDetailId(strategy.id);
      setStrategyModalOpen(true);
      void dispatch(loadStrategyPerformance({ strategyId: strategy.id, period: 'day', page: 1, pageSize: 50 }));
      void dispatch(loadStrategyMetrics({ strategyId: strategy.id }));
    },
    [dispatch]
  );

  const handleToggleStrategy = useCallback(
    (strategy: typeof strategies[number]) => {
      if (strategy.status === 'running') {
        void dispatch(stopStrategy({ strategyId: strategy.id }));
      } else {
        void dispatch(startStrategy({ strategyId: strategy.id }));
      }
    },
    [dispatch]
  );

  const handleRefreshStrategies = useCallback(() => {
    void dispatch(loadStrategies());
  }, [dispatch]);

  const handleRefreshStrategyDetail = useCallback(() => {
    if (!strategyDetailId) {
      return;
    }
    void dispatch(loadStrategyPerformance({ strategyId: strategyDetailId, period: 'day', page: 1, pageSize: 50 }));
    void dispatch(loadStrategyMetrics({ strategyId: strategyDetailId }));
  }, [dispatch, strategyDetailId]);

  const selectedStrategy = useMemo(
    () => strategies.find((strategy) => strategy.id === strategyDetailId) ?? null,
    [strategies, strategyDetailId]
  );

  const strategyMetrics = useMemo(() => {
    if (!strategyDetailId) {
      return selectedStrategy?.metricsSnapshot ?? null;
    }
    return strategyMetricsMap[strategyDetailId] ?? selectedStrategy?.metricsSnapshot ?? null;
  }, [strategyDetailId, strategyMetricsMap, selectedStrategy]);

  const strategyPerformance = useMemo(() => {
    if (!strategyDetailId) {
      return selectedStrategy?.performanceSnapshot ?? null;
    }
    return strategyPerformanceMap[strategyDetailId] ?? selectedStrategy?.performanceSnapshot ?? null;
  }, [strategyDetailId, strategyPerformanceMap, selectedStrategy]);

  if (accountStatus === 'loading' || marketStatus === 'loading' || !accountSummary || !depth) {
    return <LoadingIndicator message="正在加载仪表盘数据..." />;
  }

  if (accountStatus === 'failed' || marketStatus === 'failed') {
    return <RouteError status={500} message={marketError ?? '仪表盘数据加载失败'} />;
  }

  return (
    <div className={styles.page}>
      <div className={styles.layoutGrid}>
        <div className={styles.column}>
          <AccountSummaryCard account={accountSummary} onRefresh={handleRefreshAccount} />
          <PositionsPanel
            positions={positions}
            onSelectSymbol={handleSelectSymbol}
            onRefresh={handleRefreshPositions}
          />
          <OrdersPanel
            orders={orders}
            onSelectSymbol={handleSelectSymbol}
            onViewDetail={setSelectedOrder}
            onCancel={handleCancelOrder}
            onRefresh={handleRefreshOrders}
          />
        </div>
        <div className={styles.column}>
          <MarketMonitorPanel
            symbols={symbols}
            selectedSymbol={selectedSymbol ?? symbols[0]?.symbol ?? ''}
            timeframes={timeframes}
            selectedTimeframe={selectedTimeframe ?? timeframes[0]?.value ?? ''}
            bars={kline?.bars ?? []}
            ticker={ticker ?? null}
            availability={availability ?? null}
            depth={depth}
            fallbackMode={fallbackMode ?? null}
            monitorActive={monitorActive}
            onSymbolChange={handleSelectSymbol}
            onTimeframeChange={handleTimeframeChange}
            onToggleMonitor={handleToggleMonitor}
            onRefresh={handleRefreshMonitor}
          />
        </div>
        <div className={styles.column}>
          <RiskRulesPanel rules={riskRules} onViewRule={setSelectedRiskRule} onRefresh={handleRefreshRiskRules} />
          <StrategiesPanel
            strategies={strategies}
            onInspect={handleInspectStrategy}
            onToggle={handleToggleStrategy}
            onRefresh={handleRefreshStrategies}
          />
        </div>
      </div>
      <OrderDetailModal open={Boolean(selectedOrder)} order={selectedOrder} onClose={() => setSelectedOrder(null)} />
      <RiskRuleDetailModal open={Boolean(selectedRiskRule)} rule={selectedRiskRule} onClose={() => setSelectedRiskRule(null)} />
      <StrategyDetailModal
        open={strategyModalOpen}
        strategy={selectedStrategy}
        metrics={strategyMetrics}
        performance={strategyPerformance}
        fallbackMode={strategiesFallbackMode}
        onClose={() => {
          setStrategyModalOpen(false);
          setStrategyDetailId(null);
        }}
        onRefresh={strategyDetailId ? handleRefreshStrategyDetail : undefined}
      />
    </div>
  );
}

export default DashboardPage;
