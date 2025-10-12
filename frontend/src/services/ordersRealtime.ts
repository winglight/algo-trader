import type { AppDispatch } from '@store/index';
import { setConnectionStatus, setHeartbeat } from '@store/slices/realtimeSlice';
import { upsertOrder, updateOrder } from '@store/slices/ordersSlice';
import { fetchOrders } from '@store/thunks/orders';
import { mapOrderEventToChanges, mapOrderRecord, type OrderEventPayload } from './ordersApi';
import { resolveWsUrl } from './config.js';

interface OrdersRealtimeClientOptions {
  dispatch: AppDispatch;
  tokenProvider: () => string | null;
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

export class OrdersRealtimeClient {
  private websocket: WebSocket | null = null;
  private reconnectTimer: number | null = null;
  private pollTimer: number | null = null;
  private pollingPromise: Promise<void> | null = null;
  private refreshTimer: number | null = null;
  private started = false;

  private readonly dispatch: AppDispatch;
  private readonly tokenProvider: () => string | null;
  private readonly pollIntervalMs: number;
  private readonly refreshDebounceMs: number;

  constructor(options: OrdersRealtimeClientOptions) {
    this.dispatch = options.dispatch;
    this.tokenProvider = options.tokenProvider;
    this.pollIntervalMs = options.pollIntervalMs ?? DEFAULT_POLL_INTERVAL;
    this.refreshDebounceMs = options.refreshDebounceMs ?? DEFAULT_REFRESH_DEBOUNCE;
  }

  async connect() {
    if (this.started) {
      return;
    }
    this.started = true;
    this.openSocket();
  }

  async disconnect() {
    this.started = false;
    if (this.reconnectTimer) {
      window.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    if (this.refreshTimer) {
      window.clearTimeout(this.refreshTimer);
      this.refreshTimer = null;
    }
    this.stopPolling();
    if (this.websocket) {
      this.websocket.close();
      this.websocket = null;
    }
  }

  private openSocket() {
    const token = this.tokenProvider();
    if (!token) {
      this.dispatch(setConnectionStatus({ channel: 'orders', status: 'disconnected' }));
      this.startPolling();
      return;
    }

    const url = new URL(resolveWsUrl('/ws/events'));
    url.searchParams.set('token', token);

    const socket = new WebSocket(url.toString());
    this.websocket = socket;

    this.dispatch(setConnectionStatus({ channel: 'orders', status: 'connecting' }));

    socket.onopen = () => {
      this.dispatch(setConnectionStatus({ channel: 'orders', status: 'connected' }));
      this.stopPolling();
      this.send({ action: 'subscribe', topics: ['orders.status', 'orders.fill'] });
    };

    socket.onmessage = (event) => {
      this.handleMessage(event.data);
    };

    socket.onerror = () => {
      socket.close();
    };

    socket.onclose = () => {
      this.dispatch(setConnectionStatus({ channel: 'orders', status: 'disconnected' }));
      this.websocket = null;
      if (this.started) {
        this.scheduleReconnect();
      }
      this.startPolling();
    };
  }

  private scheduleReconnect() {
    if (this.reconnectTimer) {
      return;
    }
    this.reconnectTimer = window.setTimeout(() => {
      this.reconnectTimer = null;
      if (this.started) {
        this.openSocket();
      }
    }, 5000);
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
    if (this.refreshTimer) {
      return;
    }
    this.refreshTimer = window.setTimeout(() => {
      this.refreshTimer = null;
      void this.pollOnce();
    }, this.refreshDebounceMs);
  }

  private send(message: Record<string, unknown>) {
    if (!this.websocket || this.websocket.readyState !== WebSocket.OPEN) {
      return;
    }
    this.websocket.send(JSON.stringify(message));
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

    switch (envelope.event) {
      case 'orders.status':
        if (payload) {
          this.dispatch(upsertOrder(mapOrderRecord(payload)));
          this.scheduleRefresh();
        }
        break;
      case 'orders.fill':
        if (payload) {
          const update = mapOrderEventToChanges(payload);
          if (update) {
            this.dispatch(updateOrder(update));
          }
          this.scheduleRefresh();
        }
        break;
      default:
        break;
    }

    this.markHeartbeat(timestamp);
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
