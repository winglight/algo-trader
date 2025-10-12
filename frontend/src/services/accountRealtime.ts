import type { AppDispatch } from '@store/index';
import { setConnectionStatus, setHeartbeat, setSubscriptions } from '@store/slices/realtimeSlice';
import { setAccountSummary, setPositions } from '@store/slices/accountSlice';
import {
  mapAccountSummary,
  mapAccountPositions,
  fetchAccountSummary,
  fetchAccountPositions,
  subscribeAccount,
  unsubscribeAccount,
  type AccountSummaryPayload,
  type AccountPositionsPayload
} from './accountApi';
import { resolveWsUrl } from './config.js';

interface AccountRealtimeClientOptions {
  dispatch: AppDispatch;
  tokenProvider: () => string | null;
  pollIntervalMs?: number;
}

interface WebSocketEventPayload {
  type?: string;
  event?: string;
  payload?: unknown;
  topics?: string[];
  timestamp?: string;
  action?: string;
}

const DEFAULT_POLL_INTERVAL = 15000;

export class AccountRealtimeClient {
  private readonly dispatch: AppDispatch;
  private readonly tokenProvider: () => string | null;
  private readonly pollIntervalMs: number;
  private websocket: WebSocket | null = null;
  private reconnectTimer: number | null = null;
  private pollTimer: number | null = null;
  private started = false;
  private subscribed = false;
  private pollingPromise: Promise<void> | null = null;

  constructor(options: AccountRealtimeClientOptions) {
    this.dispatch = options.dispatch;
    this.tokenProvider = options.tokenProvider;
    this.pollIntervalMs = options.pollIntervalMs ?? DEFAULT_POLL_INTERVAL;
  }

  async connect() {
    if (this.started) {
      return;
    }
    this.started = true;
    await this.ensureSubscription();
    this.openSocket();
  }

  async disconnect() {
    this.started = false;
    if (this.reconnectTimer) {
      window.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    this.stopPolling();
    if (this.websocket) {
      this.websocket.close();
      this.websocket = null;
    }
    await this.releaseSubscription();
  }

  private async ensureSubscription() {
    if (this.subscribed) {
      return;
    }
    const token = this.tokenProvider();
    if (!token) {
      return;
    }
    try {
      await subscribeAccount(token);
      this.subscribed = true;
    } catch (error) {
      console.warn('Failed to subscribe account updates:', error);
    }
  }

  private async releaseSubscription() {
    if (!this.subscribed) {
      return;
    }
    const token = this.tokenProvider();
    if (!token) {
      this.subscribed = false;
      return;
    }
    try {
      await unsubscribeAccount(token);
    } catch (error) {
      console.warn('Failed to unsubscribe account updates:', error);
    } finally {
      this.subscribed = false;
    }
  }

  private openSocket() {
    const token = this.tokenProvider();
    if (!token) {
      this.dispatch(setConnectionStatus({ channel: 'account', status: 'disconnected' }));
      this.startPolling();
      return;
    }

    const url = new URL(resolveWsUrl('/ws/events'));
    url.searchParams.set('token', token);
    const socket = new WebSocket(url.toString());
    this.websocket = socket;
    this.dispatch(setConnectionStatus({ channel: 'account', status: 'connecting' }));

    socket.onopen = () => {
      this.dispatch(setConnectionStatus({ channel: 'account', status: 'connected' }));
      this.stopPolling();
      this.send({ action: 'subscribe', topics: ['account.snapshot', 'positions.update'] });
    };

    socket.onmessage = (event) => {
      this.handleMessage(event.data);
    };

    socket.onerror = () => {
      socket.close();
    };

    socket.onclose = () => {
      this.dispatch(setConnectionStatus({ channel: 'account', status: 'disconnected' }));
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
      const [summary, positions] = await Promise.all([
        fetchAccountSummary(token, { refresh: true }),
        fetchAccountPositions(token, { refresh: true })
      ]);
      this.dispatch(setAccountSummary(mapAccountSummary(summary)));
      this.dispatch(setPositions(mapAccountPositions(positions)));
      this.dispatch(
        setHeartbeat({
          channel: 'account',
          timestamp: new Date().toISOString()
        })
      );
    } catch (error) {
      console.warn('轮询账户数据失败：', error);
    }
  }

  private handleMessage(raw: string) {
    try {
      const payload: WebSocketEventPayload = JSON.parse(raw);
      switch (payload.type) {
        case 'welcome':
          if (Array.isArray(payload.topics)) {
            this.dispatch(setSubscriptions(payload.topics));
          }
          break;
        case 'ack':
          if (payload.action === 'subscribe' && Array.isArray(payload.topics)) {
            this.dispatch(setSubscriptions(payload.topics));
          }
          break;
        case 'event':
          this.handleEvent(payload);
          break;
        case 'pong':
          this.dispatch(
            setHeartbeat({
              channel: 'account',
              timestamp: new Date().toISOString()
            })
          );
          break;
        default:
          break;
      }
    } catch (error) {
      console.warn('无法解析 WebSocket 消息：', raw, error);
    }
  }

  private handleEvent(payload: WebSocketEventPayload) {
    if (!payload.event) {
      return;
    }

    if (payload.timestamp) {
      const eventTime = Date.parse(payload.timestamp);
      if (!Number.isNaN(eventTime)) {
        const latency = Math.max(0, Date.now() - eventTime);
        this.dispatch(
          setHeartbeat({
            channel: 'account',
            timestamp: new Date().toISOString(),
            latencyMs: latency
          })
        );
      }
    }

    switch (payload.event) {
      case 'account.snapshot':
        this.handleAccountSnapshot(payload.payload);
        break;
      case 'positions.update':
        this.handlePositionsUpdate(payload.payload);
        break;
      default:
        break;
    }
  }

  private handleAccountSnapshot(data: unknown) {
    if (!data || typeof data !== 'object') {
      return;
    }
    try {
      const summary = mapAccountSummary(data as AccountSummaryPayload);
      this.dispatch(setAccountSummary(summary));
    } catch (error) {
      console.warn('处理账户快照失败：', error);
    }
  }

  private handlePositionsUpdate(data: unknown) {
    if (!data || typeof data !== 'object') {
      return;
    }
    try {
      const positions = mapAccountPositions(data as AccountPositionsPayload);
      this.dispatch(setPositions(positions));
    } catch (error) {
      console.warn('处理持仓更新失败：', error);
    }
  }

  private send(message: Record<string, unknown>) {
    if (!this.websocket || this.websocket.readyState !== WebSocket.OPEN) {
      return;
    }
    this.websocket.send(JSON.stringify(message));
  }
}
