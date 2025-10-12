import AccountSummaryCard from '@features/dashboard/components/AccountSummaryCard';
import ChartArea from '@features/dashboard/components/ChartArea';
import DepthPanel from '@features/dashboard/components/DepthPanel';
import NotificationFeed from '@features/dashboard/components/NotificationFeed';
import OrdersPanel from '@features/dashboard/components/OrdersPanel';
import PositionsPanel from '@features/dashboard/components/PositionsPanel';
import RiskRulesPanel from '@features/dashboard/components/RiskRulesPanel';
import StrategiesPanel from '@features/dashboard/components/StrategiesPanel';
import SymbolToolbar from '@features/dashboard/components/SymbolToolbar';
import LoadingIndicator from '@components/layout/LoadingIndicator';
import RouteError from '@components/layout/RouteError';
import { useCallback, useEffect, useRef } from 'react';
import { useStore } from 'react-redux';
import { AccountRealtimeClient } from '@services/accountRealtime';
import { MarketRealtimeClient } from '@services/marketRealtime';
import { RiskRealtimeClient } from '@services/riskRealtime';
import OrdersRealtimeClient from '@services/ordersRealtime';
import NotificationsRealtimeClient from '@services/notificationsRealtime';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import type { RootState } from '@store/index';
import { initializeDashboard } from '@store/thunks/initializeDashboard';
import { fetchMarketSnapshot } from '@store/thunks/fetchMarketSnapshot';
import { setSelectedSymbol, setSelectedTimeframe } from '@store/slices/marketSlice';
import {
  acknowledgeAllNotifications,
  acknowledgeNotificationById,
  deleteNotificationById,
  fetchNotifications
} from '@store/thunks/notifications';
import PageHeader from './components/PageHeader';
import styles from './PageLayout.module.css';

function DashboardPage() {
  const dispatch = useAppDispatch();
  const store = useStore<RootState>();

  const accountSummary = useAppSelector((state) => state.account.summary);
  const positions = useAppSelector((state) => state.account.positions);
  const orders = useAppSelector((state) => state.orders.items);
  const ordersStatus = useAppSelector((state) => state.orders.status);
  const riskRules = useAppSelector((state) => state.risk.rules);
  const strategies = useAppSelector((state) => state.strategies.items);
  const notificationsState = useAppSelector((state) => state.notifications);
  const {
    items: notifications,
    total: notificationsTotal,
    unreadCount: notificationsUnread,
    status: notificationsStatus,
    error: notificationsError,
    lastFetchedAt: notificationsLastFetchedAt,
    acknowledgingIds: notificationsAcknowledging,
    deletingIds: notificationsDeleting
  } = notificationsState;
  const depth = useAppSelector((state) => state.market.depth);
  const symbols = useAppSelector((state) => state.market.symbols);
  const selectedSymbol = useAppSelector((state) => state.market.selectedSymbol);
  const timeframes = useAppSelector((state) => state.market.timeframes);
  const selectedTimeframe = useAppSelector((state) => state.market.selectedTimeframe);
  const kline = useAppSelector((state) => state.market.kline);
  const availability = useAppSelector((state) => state.market.availability);
  const ticker = useAppSelector((state) => state.market.ticker);
  const fallbackMode = useAppSelector((state) => state.market.fallbackMode);
  const accountStatus = useAppSelector((state) => state.account.status);
  const marketStatus = useAppSelector((state) => state.market.status);
  const accountError = useAppSelector((state) => state.account.error);
  const token = useAppSelector((state) => state.auth.token);
  const ordersReady = ordersStatus === 'succeeded' || ordersStatus === 'loading';
  const notificationsReady = notificationsStatus === 'succeeded' || notificationsStatus === 'loading';

  const marketRealtimeRef = useRef<MarketRealtimeClient | null>(null);
  const riskRealtimeRef = useRef<RiskRealtimeClient | null>(null);
  const ordersRealtimeRef = useRef<OrdersRealtimeClient | null>(null);
  const notificationsRealtimeRef = useRef<NotificationsRealtimeClient | null>(null);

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
    if (marketStatus !== 'succeeded' || !token) {
      return;
    }
    const client = new MarketRealtimeClient({
      dispatch,
      tokenProvider: () => store.getState().auth.token,
      symbolProvider: () =>
        store.getState().market.selectedSymbol ?? store.getState().market.symbols[0]?.symbol ?? null,
      timeframeProvider: () =>
        store.getState().market.selectedTimeframe ??
        store.getState().market.timeframes[0]?.value ??
        null
    });
    marketRealtimeRef.current = client;
    void client.connect();
    return () => {
      marketRealtimeRef.current = null;
      void client.disconnect();
    };
  }, [dispatch, marketStatus, store, token]);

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
    if (!selectedSymbol || !selectedTimeframe || !token) {
      return;
    }
    void dispatch(fetchMarketSnapshot({ symbol: selectedSymbol, timeframe: selectedTimeframe }));
  }, [dispatch, selectedSymbol, selectedTimeframe, token]);

  const handleRefreshNotifications = useCallback(() => {
    void dispatch(fetchNotifications({ limit: 30 }));
  }, [dispatch]);

  const handleMarkAllNotificationsRead = useCallback(() => {
    void dispatch(acknowledgeAllNotifications());
  }, [dispatch]);

  const handleMarkNotificationRead = useCallback(
    (id: string) => {
      void dispatch(acknowledgeNotificationById(id));
    },
    [dispatch]
  );

  const handleDeleteNotification = useCallback(
    (id: string) => {
      void dispatch(deleteNotificationById(id));
    },
    [dispatch]
  );

  if (accountStatus === 'loading' || marketStatus === 'loading' || !accountSummary || !depth) {
    return <LoadingIndicator message="正在加载仪表盘数据..." />;
  }

  if (accountStatus === 'failed' || marketStatus === 'failed') {
    return <RouteError status={500} message={accountError ?? '仪表盘数据加载失败'} />;
  }

  return (
    <div className={styles.page}>
      <PageHeader
        title="实时监控仪表盘"
        description="集中展示账户、订单、策略与风险状态，支持行情订阅与告警处理。"
        actions={[
          { label: '刷新数据', variant: 'primary' },
          { label: '订阅管理', variant: 'outline' }
        ]}
      />
      <SymbolToolbar
        symbols={symbols}
        selectedSymbol={selectedSymbol ?? symbols[0]?.symbol ?? ''}
        timeframes={timeframes}
        selectedTimeframe={selectedTimeframe ?? timeframes[0]?.value ?? ''}
        onSymbolChange={(symbol) => dispatch(setSelectedSymbol(symbol))}
        onTimeframeChange={(value) => dispatch(setSelectedTimeframe(value))}
      />
      <div className={styles.dashboardGrid}>
        <div className={styles.column}>
          <AccountSummaryCard account={accountSummary} />
          <PositionsPanel positions={positions} />
          <OrdersPanel orders={orders} />
        </div>
        <div className={styles.column}>
          <ChartArea
            symbol={selectedSymbol ?? ''}
            timeframe={selectedTimeframe ?? ''}
            bars={kline?.bars ?? []}
            ticker={ticker ?? null}
            availability={availability ?? null}
            fallbackMode={fallbackMode ?? null}
          />
          <DepthPanel depth={depth} fallbackMode={fallbackMode ?? null} />
        </div>
        <div className={styles.column}>
          <RiskRulesPanel rules={riskRules} />
          <StrategiesPanel strategies={strategies} />
          <NotificationFeed
            notifications={notifications}
            total={notificationsTotal}
            unreadCount={notificationsUnread}
            status={notificationsStatus}
            error={notificationsError}
            lastFetchedAt={notificationsLastFetchedAt}
            acknowledgingIds={notificationsAcknowledging}
            deletingIds={notificationsDeleting}
            onRefresh={handleRefreshNotifications}
            onMarkAllRead={handleMarkAllNotificationsRead}
            onMarkAsRead={handleMarkNotificationRead}
            onDelete={handleDeleteNotification}
          />
        </div>
      </div>
    </div>
  );
}

export default DashboardPage;
