import type { AppDispatch, RootState } from '@store/index';
import { setConnectionStatus, setHeartbeat } from '@store/slices/realtimeSlice';
import { logout } from '@store/slices/authSlice';
import { setOrdersSnapshot, upsertOrder, updateOrder } from '@store/slices/ordersSlice';
import { fetchOrders } from '@store/thunks/orders';
import type { FetchOrdersResult } from '@store/thunks/orders';
import { loadStrategyPerformanceSummary, loadStrategyMetrics } from '@store/thunks/strategies';
import { isScreenerStrategy } from '../features/strategies/utils/strategyKind';
import {
  mapOrderEventToChanges,
  mapOrderRecord,
  type OrderEventPayload,
  type OrderRecordPayload
} from './ordersApi';
import { refreshAccountPositions, refreshAccountSummary } from '@store/thunks/account';
import {
  isAuthenticationFailureCloseEvent,
  subscribeWebSocket,
  type WebSocketSubscription
} from './websocketHub';
import { pushNotification } from '@store/slices/notificationsSlice';
import type { NotificationItem } from '@features/dashboard/types';
import { SCREENER_KEYWORDS, includesKeyword } from '@features/strategies/components/strategyKeywords';

interface OrdersRealtimeClientOptions {
  dispatch: AppDispatch;
  tokenProvider: () => string | null;
  stateProvider?: () => RootState;
  pollIntervalMs?: number;
  refreshDebounceMs?: number;
}

interface WebSocketEnvelope {
  type?: string;
  event?: string;
  payload?: unknown;
  timestamp?: string;
  action?: string;
  topics?: string[];
}

const DEFAULT_POLL_INTERVAL = 15000;
const DEFAULT_REFRESH_DEBOUNCE = 1200;
const DEFAULT_STRATEGY_REFRESH_DEBOUNCE = 1000;

const ORDER_STATUS_EVENTS = new Set(['filled', 'cancelled', 'canceled', 'apicancelled', 'rejected', 'inactive']);

const parseOrdersSnapshot = (
  payload: unknown,
  fallbackTimestamp?: string
): FetchOrdersResult | null => {
  if (!payload || typeof payload !== 'object') {
    return null;
  }
  const record = payload as Record<string, unknown>;
  const rawItems = Array.isArray(record.items)
    ? record.items
    : Array.isArray(record.orders)
      ? record.orders
      : [];
  const items = rawItems
    .filter((item): item is OrderRecordPayload => !!item && typeof item === 'object')
    .map((item) => mapOrderRecord(item));
  const metadata =
    record.metadata && typeof record.metadata === 'object'
      ? (record.metadata as Record<string, unknown>)
      : undefined;
  const totalMetadata =
    metadata && typeof metadata.total === 'number' ? metadata.total : undefined;
  const total =
    typeof record.total === 'number'
      ? record.total
      : totalMetadata !== undefined
        ? totalMetadata
        : items.length;
  const page = typeof record.page === 'number' ? record.page : 1;
  const pageSizeCandidate =
    typeof record.page_size === 'number'
      ? record.page_size
      : typeof record.pageSize === 'number'
        ? record.pageSize
        : items.length;
  const pageSize = pageSizeCandidate > 0 ? pageSizeCandidate : items.length;
  const hasNextMetadata =
    metadata && typeof metadata.has_next === 'boolean'
      ? metadata.has_next
      : metadata && typeof metadata.hasNext === 'boolean'
        ? metadata.hasNext
        : undefined;
  const hasNext =
    typeof record.has_next === 'boolean'
      ? record.has_next
      : typeof record.hasNext === 'boolean'
        ? record.hasNext
        : hasNextMetadata !== undefined
          ? hasNextMetadata
          : false;
  const metadataTimestamp =
    metadata && typeof metadata.timestamp === 'string'
      ? metadata.timestamp
      : undefined;
  const receivedAtCandidate =
    typeof record.received_at === 'string'
      ? record.received_at
      : typeof record.receivedAt === 'string'
        ? record.receivedAt
        : metadataTimestamp;
  const receivedAt = receivedAtCandidate ?? fallbackTimestamp ?? new Date().toISOString();
  return {
    items,
    total,
    page,
    pageSize: pageSize > 0 ? pageSize : items.length,
    hasNext,
    receivedAt
  };
};

const resolveOrderIdentifier = (payload: OrderEventPayload): string | null => {
  const candidates = [payload.id, payload.order_id, payload.client_order_id, payload.ib_order_id];
  for (const candidate of candidates) {
    if (candidate === undefined || candidate === null) {
      continue;
    }
    const text = String(candidate).trim();
    if (text) {
      return text;
    }
  }
  return null;
};

export class OrdersRealtimeClient {
  private socketHandle: WebSocketSubscription | null = null;
  private pollTimer: number | null = null;
  private pollingPromise: Promise<void> | null = null;
  private refreshTimer: number | null = null;
  private accountRefreshTimer: number | null = null;
  private started = false;
  private snapshotAvailable = false;

  private readonly dispatch: AppDispatch;
  private readonly tokenProvider: () => string | null;
  private readonly stateProvider?: () => RootState;
  private readonly pollIntervalMs: number;
  private readonly refreshDebounceMs: number;
  private readonly strategyRefreshDebounceMs: number;
  private strategyRefreshTimers = new Map<string, number>();
  private strategyRefreshAllTimer: number | null = null;
  private didInitialStrategyRefresh = false;

  constructor(options: OrdersRealtimeClientOptions) {
    this.dispatch = options.dispatch;
    this.tokenProvider = options.tokenProvider;
    this.stateProvider = options.stateProvider;
    this.pollIntervalMs = options.pollIntervalMs ?? DEFAULT_POLL_INTERVAL;
    this.refreshDebounceMs = options.refreshDebounceMs ?? DEFAULT_REFRESH_DEBOUNCE;
    this.strategyRefreshDebounceMs = DEFAULT_STRATEGY_REFRESH_DEBOUNCE;
  }

  async connect() {
    if (this.started) {
      return;
    }
    this.started = true;
    this.snapshotAvailable = false;
    this.openSocket();
  }

  async disconnect() {
    this.started = false;
    this.snapshotAvailable = false;
    this.cancelPendingRefresh();
    if (this.accountRefreshTimer) {
      window.clearTimeout(this.accountRefreshTimer);
      this.accountRefreshTimer = null;
    }
    this.strategyRefreshTimers.forEach((timer) => window.clearTimeout(timer));
    this.strategyRefreshTimers.clear();
    if (this.strategyRefreshAllTimer) {
      window.clearTimeout(this.strategyRefreshAllTimer);
      this.strategyRefreshAllTimer = null;
    }
    this.stopPolling();
    this.socketHandle?.dispose();
    this.socketHandle = null;
    this.didInitialStrategyRefresh = false;
  }

  private openSocket() {
    const token = this.tokenProvider();
    if (!token) {
      this.dispatch(setConnectionStatus({ channel: 'orders', status: 'disconnected' }));
      this.snapshotAvailable = false;
      this.cancelPendingRefresh();
      this.startPolling();
      return;
    }
    this.dispatch(setConnectionStatus({ channel: 'orders', status: 'connecting' }));
    this.socketHandle?.dispose();
    this.socketHandle = subscribeWebSocket({
      name: 'ws',
      tokenProvider: this.tokenProvider,
      onOpen: () => {
        this.dispatch(setConnectionStatus({ channel: 'orders', status: 'connected' }));
        this.stopPolling();
        this.snapshotAvailable = false;
        if (!this.didInitialStrategyRefresh) {
          this.queueAllStrategiesRefresh();
          this.didInitialStrategyRefresh = true;
        }
        this.send({ action: 'subscribe', topics: ['orders.status', 'orders.fill', 'orders.snapshot'] });
      },
      onMessage: (data) => {
        this.handleMessage(data);
      },
      onError: () => {
        this.dispatch(setConnectionStatus({ channel: 'orders', status: 'connecting' }));
      },
      onClose: (event) => {
        if (isAuthenticationFailureCloseEvent(event)) {
          this.dispatch(logout());
          return;
        }
        this.dispatch(setConnectionStatus({ channel: 'orders', status: 'disconnected' }));
        this.snapshotAvailable = false;
        this.cancelPendingRefresh();
        if (this.started) {
          this.startPolling();
        }
      }
    });
  }

  private startPolling() {
    if (this.pollTimer || !this.started) {
      return;
    }
    this.pollTimer = window.setInterval(() => {
      if (!this.pollingPromise) {
        this.pollingPromise = this.pollOnce().finally(() => {
          this.pollingPromise = null;
        });
      }
    }, this.pollIntervalMs);
    void this.pollOnce();
  }

  private stopPolling() {
    if (this.pollTimer) {
      window.clearInterval(this.pollTimer);
      this.pollTimer = null;
    }
  }

  private async pollOnce() {
    const token = this.tokenProvider();
    if (!token) {
      return;
    }
    try {
      await this.dispatch(fetchOrders()).unwrap();
      this.dispatch(
        setHeartbeat({
          channel: 'orders',
          timestamp: new Date().toISOString()
        })
      );
    } catch (error) {
      console.warn('轮询订单数据失败：', error);
    }
  }

  private scheduleRefresh() {
    if (this.snapshotAvailable || this.refreshTimer) {
      return;
    }
    this.refreshTimer = window.setTimeout(() => {
      this.refreshTimer = null;
      void this.pollOnce();
    }, this.refreshDebounceMs);
  }

  private cancelPendingRefresh() {
    if (this.refreshTimer) {
      window.clearTimeout(this.refreshTimer);
      this.refreshTimer = null;
    }
  }

  private send(message: Record<string, unknown>) {
    this.socketHandle?.send(message);
  }

  private triggerAccountRefresh() {
    if (this.accountRefreshTimer) {
      return;
    }
    this.accountRefreshTimer = window.setTimeout(() => {
      this.accountRefreshTimer = null;
      void this.dispatch(refreshAccountPositions());
      void this.dispatch(refreshAccountSummary());
    }, this.refreshDebounceMs);
  }

  private emitOrderNotification(payload: OrderEventPayload, timestamp?: string) {
    const statusRaw = payload.status ? String(payload.status) : '';
    if (!statusRaw) {
      return;
    }
    const statusKey = statusRaw.replace(/\s+/g, '').toLowerCase();
    if (!ORDER_STATUS_EVENTS.has(statusKey)) {
      return;
    }

    const identifier = resolveOrderIdentifier(payload);
    const symbol = payload.symbol ? String(payload.symbol) : undefined;
    const filled = payload.filled_quantity ?? payload.filled;
    const formattedFilled =
      filled !== null && filled !== undefined && !Number.isNaN(Number(filled))
        ? Number(filled).toString()
        : null;

    const descriptors: Record<string, { title: string; message: string; severity: NotificationItem['severity']; event: string }> = {
      filled: {
        title: '订单已成交',
        message: `${symbol ?? '订单'}${identifier ? ` (${identifier})` : ''} 已成交${formattedFilled ? `，成交量 ${formattedFilled}` : ''}`,
        severity: 'info',
        event: 'order_filled'
      },
      cancelled: {
        title: '订单已撤销',
        message: `${symbol ?? '订单'}${identifier ? ` (${identifier})` : ''} 已撤销`,
        severity: 'warning',
        event: 'order_cancelled'
      },
      canceled: {
        title: '订单已撤销',
        message: `${symbol ?? '订单'}${identifier ? ` (${identifier})` : ''} 已撤销`,
        severity: 'warning',
        event: 'order_cancelled'
      },
      apicancelled: {
        title: '订单已撤销',
        message: `${symbol ?? '订单'}${identifier ? ` (${identifier})` : ''} 已撤销`,
        severity: 'warning',
        event: 'order_cancelled'
      },
      rejected: {
        title: '订单被拒绝',
        message: `${symbol ?? '订单'}${identifier ? ` (${identifier})` : ''} 被交易所拒绝`,
        severity: 'error',
        event: 'order_rejected'
      },
      inactive: {
        title: '订单已失效',
        message: `${symbol ?? '订单'}${identifier ? ` (${identifier})` : ''} 已失效`,
        severity: 'warning',
        event: 'order_inactive'
      }
    };

    const descriptor = descriptors[statusKey];
    if (!descriptor) {
      return;
    }

    const notification: NotificationItem = {
      id: `order-${identifier ?? symbol ?? 'unknown'}-${Date.now()}`,
      severity: descriptor.severity,
      title: descriptor.title,
      message: descriptor.message,
      timestamp: timestamp ?? new Date().toISOString(),
      channel: 'orders',
      status: statusRaw,
      event: descriptor.event
    };

    this.dispatch(pushNotification(notification));
  }

  private handleMessage(raw: string) {
    let envelope: WebSocketEnvelope;
    try {
      envelope = JSON.parse(raw) as WebSocketEnvelope;
    } catch (error) {
      console.warn('无法解析订单 WebSocket 消息：', raw, error);
      return;
    }

    switch (envelope.type) {
      case 'event':
        this.handleEvent(envelope);
        break;
      case 'pong':
        this.dispatch(
          setHeartbeat({
            channel: 'orders',
            timestamp: new Date().toISOString()
          })
        );
        break;
      default:
        break;
    }
  }

  private handleEvent(envelope: WebSocketEnvelope) {
    if (!envelope.event) {
      return;
    }

    const payload = envelope.payload as OrderEventPayload | undefined;
    const timestamp = envelope.timestamp;
    let heartbeatTimestamp = timestamp;

    switch (envelope.event) {
      case 'orders.status':
        if (payload) {
          this.dispatch(upsertOrder(mapOrderRecord(payload)));
          this.scheduleRefresh();
          const statusText =
            typeof payload.status === 'string' ? payload.status.trim().toLowerCase() : '';
          const normalizedStatus = statusText.replace(/\s+/g, ' ');
          const strategyId = this.resolveStrategyId(payload);
          if (payload.status_changed !== false) {
            if (
              [
                'filled',
                'cancelled',
                'canceled',
                'api cancelled',
                'apicancelled',
                'rejected',
                'inactive'
              ].some((token) => normalizedStatus.includes(token))
            ) {
              this.triggerAccountRefresh();
              if (normalizedStatus.includes('filled')) {
                if (!this.queueStrategyRefresh(strategyId)) {
                  this.queueAllStrategiesRefresh();
                }
              }
            }
          }
          if (payload.status_changed !== false) {
            this.emitOrderNotification(payload, envelope.timestamp);
          }
        }
        break;
      case 'orders.fill':
        if (payload) {
          const update = mapOrderEventToChanges(payload);
          if (update) {
            this.dispatch(updateOrder(update));
          }
          this.scheduleRefresh();
          this.triggerAccountRefresh();
          if (!this.queueStrategyRefresh(this.resolveStrategyId(payload))) {
            this.queueAllStrategiesRefresh();
          }
        }
        break;
      case 'orders.snapshot':
        {
          const snapshot = parseOrdersSnapshot(payload, timestamp);
          if (snapshot) {
            this.snapshotAvailable = true;
            this.cancelPendingRefresh();
            this.stopPolling();
            this.dispatch(setOrdersSnapshot(snapshot));
            heartbeatTimestamp = snapshot.receivedAt;
          }
        }
        break;
      default:
        break;
    }

    this.markHeartbeat(heartbeatTimestamp);
  }

  private resolveStrategyId(payload: OrderEventPayload): string | null {
    const metadata =
      payload.metadata && typeof payload.metadata === 'object'
        ? (payload.metadata as Record<string, unknown>)
        : null;
    const metadataStrategyName =
      metadata && typeof metadata.strategy_name === 'string' && metadata.strategy_name.trim()
        ? metadata.strategy_name.trim()
        : null;
    const metadataStrategy =
      metadata && typeof metadata.strategy === 'string' && metadata.strategy.trim()
        ? metadata.strategy.trim()
        : null;
    const candidateRaw =
      (typeof payload.strategy_name === 'string' && payload.strategy_name.trim()
        ? payload.strategy_name.trim()
        : null) ??
      (typeof payload.strategy === 'string' && payload.strategy.trim()
        ? payload.strategy.trim()
        : null) ??
      metadataStrategyName ??
      metadataStrategy;
    if (!candidateRaw) {
      return null;
    }
    if (/^\d+$/.test(candidateRaw)) {
      return candidateRaw;
    }
    if (!this.stateProvider) {
      return null;
    }
    const state = this.stateProvider();
    const normalized = candidateRaw.toLowerCase();
    const match = state.strategies.items.find((item) => {
      const idMatch = item.id.toLowerCase() === normalized;
      const nameMatch = item.name.toLowerCase() === normalized;
      const templateMatch =
        typeof item.templateId === 'string'
          ? item.templateId.toLowerCase() === normalized
          : false;
      return idMatch || nameMatch || templateMatch;
    });
    return match ? match.id : null;
  }

  private queueStrategyRefresh(strategyId: string | null) {
    if (!strategyId) {
      return false;
    }

    // 针对单个策略刷新
    if (this.stateProvider) {
      const strategy = this.stateProvider().strategies.items.find(s => s.id === strategyId);
      if (strategy && isScreenerStrategy(strategy)) {
        return true;
      }
      // 如果找不到策略，可能是因为策略列表还没加载完成，或者策略ID无效
      // 在这种情况下，我们保守起见，不进行刷新，避免对 screener 策略或其他无效ID发起请求
      if (!strategy) {
        return false;
      }
    }

    if (this.strategyRefreshTimers.has(strategyId)) {
      return true;
    }
    const timer = window.setTimeout(() => {
      this.strategyRefreshTimers.delete(strategyId);
      const token = this.tokenProvider();
      if (!token) {
        return;
      }

      if (this.stateProvider) {
        const state = this.stateProvider();
        const strategy = state.strategies.items.find((s) => s.id === strategyId);
        if (strategy && isScreenerStrategy(strategy)) {
          return;
        }
        // Double check: if strategy is still missing, don't refresh
        if (!strategy) {
          return;
        }
      }

      this.dispatch(loadStrategyPerformanceSummary({ strategyId, period: 'day', page: 1, pageSize: 10 }));
      this.dispatch(loadStrategyMetrics({ strategyId, period: 'day' }));
    }, this.strategyRefreshDebounceMs);
    this.strategyRefreshTimers.set(strategyId, timer);
    return true;
  }

  private queueAllStrategiesRefresh() {
    if (this.strategyRefreshAllTimer || !this.stateProvider) {
      return;
    }
    this.strategyRefreshAllTimer = window.setTimeout(() => {
      this.strategyRefreshAllTimer = null;
      const token = this.tokenProvider();
      if (!token || !this.stateProvider) {
        return;
      }
      const items = this.stateProvider().strategies.items;
      for (const item of items) {
        if (isScreenerStrategy(item)) {
          continue;
        }
        this.dispatch(loadStrategyPerformanceSummary({ strategyId: item.id, period: 'day', page: 1, pageSize: 10 }));
        this.dispatch(loadStrategyMetrics({ strategyId: item.id, period: 'day' }));
      }
    }, this.strategyRefreshDebounceMs);
  }

  private markHeartbeat(timestamp?: string) {
    let latency: number | undefined;
    if (timestamp) {
      const eventTime = Date.parse(timestamp);
      if (!Number.isNaN(eventTime)) {
        latency = Math.max(0, Date.now() - eventTime);
      }
    }

    this.dispatch(
      setHeartbeat({
        channel: 'orders',
        timestamp: new Date().toISOString(),
        latencyMs: latency
      })
    );
  }
}

export default OrdersRealtimeClient;
