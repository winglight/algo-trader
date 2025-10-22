import type { AppDispatch } from '@store/index';
import { setConnectionStatus, setHeartbeat, setSubscriptions } from '@store/slices/realtimeSlice';
import { setAccountSummary, setPositions } from '@store/slices/accountSlice';
import { logout } from '@store/slices/authSlice';
import {
  mapAccountSummary,
  mapAccountPositions,
  fetchAccountSummary,
  fetchAccountPositions,
  subscribeAccount,
  unsubscribeAccount,
  type AccountSummaryPayload,
  type AccountPositionsPayload,
  type AccountSubscriptionStatus,
  type FetchJsonResult
} from './accountApi';
import {
  isAuthenticationFailureCloseEvent,
  subscribeWebSocket,
  type WebSocketSubscription
} from './websocketHub';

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

const DEFAULT_POLL_INTERVAL = 2500;

export interface AccountRealtimeDependencies {
  subscribeAccount: typeof subscribeAccount;
  unsubscribeAccount: typeof unsubscribeAccount;
  fetchAccountSummary: typeof fetchAccountSummary;
  fetchAccountPositions: typeof fetchAccountPositions;
  subscribeWebSocket: typeof subscribeWebSocket;
}

export const accountRealtimeDependencies: AccountRealtimeDependencies = {
  subscribeAccount,
  unsubscribeAccount,
  fetchAccountSummary,
  fetchAccountPositions,
  subscribeWebSocket
};

export class AccountRealtimeClient {
  private readonly dispatch: AppDispatch;
  private readonly tokenProvider: () => string | null;
  private readonly pollIntervalMs: number;
  private socketHandle: WebSocketSubscription | null = null;
  private pollTimer: number | null = null;
  private started = false;
  private subscribed = false;
  private pollingPromise: Promise<void> | null = null;
  private offline = false;
  private retryTimer: number | null = null;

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
    await this.refreshConnection();
  }

  async disconnect() {
    this.started = false;
    this.clearRetryTimer();
    this.stopPolling();
    this.socketHandle?.dispose();
    this.socketHandle = null;
    this.offline = false;
    await this.releaseSubscription();
  }

  private async ensureSubscription(): Promise<boolean> {
    if (this.subscribed) {
      return true;
    }
    const token = this.tokenProvider();
    if (!token) {
      return false;
    }
    try {
      const result = await accountRealtimeDependencies.subscribeAccount(token);
      if (this.isOfflineResponse(result)) {
        this.handleOffline();
        return false;
      }
      this.offline = false;
      this.subscribed = true;
      this.clearRetryTimer();
      return true;
    } catch (error) {
      console.warn('Failed to subscribe account updates:', error);
      return false;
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
      await accountRealtimeDependencies.unsubscribeAccount(token);
    } catch (error) {
      console.warn('Failed to unsubscribe account updates:', error);
    } finally {
      this.subscribed = false;
    }
  }

  private async refreshConnection() {
    const subscribed = await this.ensureSubscription();
    if (!this.started) {
      return;
    }
    if (subscribed) {
      this.openSocket();
    }
  }

  private clearRetryTimer() {
    if (this.retryTimer) {
      window.clearTimeout(this.retryTimer);
      this.retryTimer = null;
    }
  }

  private scheduleRetry() {
    if (this.retryTimer || !this.started) {
      return;
    }
    this.retryTimer = window.setTimeout(() => {
      this.retryTimer = null;
      if (!this.started) {
        return;
      }
      void this.refreshConnection();
    }, this.pollIntervalMs);
  }

  private handleOffline() {
    this.subscribed = false;
    if (!this.offline) {
      this.offline = true;
      this.dispatch(setConnectionStatus({ channel: 'account', status: 'offline' }));
      this.stopPolling();
      this.socketHandle?.dispose();
      this.socketHandle = null;
    }
    this.scheduleRetry();
  }

  private isOfflineResponse(
    result: FetchJsonResult<AccountSubscriptionStatus>
  ): boolean {
    const status = result?.data?.status;
    if (typeof status === 'string' && status.toLowerCase() === 'offline') {
      return true;
    }
    const warning = result?.serviceStatus;
    if (typeof warning !== 'string') {
      return false;
    }
    const normalized = warning.toLowerCase();
    return normalized.includes('offline') || normalized.includes('unavailable');
  }

  private openSocket() {
    const token = this.tokenProvider();
    if (this.offline) {
      this.dispatch(setConnectionStatus({ channel: 'account', status: 'offline' }));
      return;
    }
    if (!token) {
      this.dispatch(setConnectionStatus({ channel: 'account', status: 'disconnected' }));
      this.startPolling();
      return;
    }
    this.dispatch(setConnectionStatus({ channel: 'account', status: 'connecting' }));
    this.socketHandle?.dispose();
    this.socketHandle = accountRealtimeDependencies.subscribeWebSocket({
      name: 'ws',
      tokenProvider: this.tokenProvider,
      onOpen: () => {
        this.dispatch(setConnectionStatus({ channel: 'account', status: 'connected' }));
        this.stopPolling();
        this.send({ action: 'subscribe', topics: ['account.snapshot', 'positions.update'] });
      },
      onMessage: (data) => {
        this.handleMessage(data);
      },
      onError: () => {
        this.dispatch(setConnectionStatus({ channel: 'account', status: 'connecting' }));
      },
      onClose: (event) => {
        if (isAuthenticationFailureCloseEvent(event)) {
          this.dispatch(logout());
          return;
        }
        this.dispatch(setConnectionStatus({ channel: 'account', status: 'disconnected' }));
        if (this.started) {
          this.startPolling();
        }
      }
    });
  }

  private startPolling() {
    if (this.pollTimer || !this.started || this.offline) {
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
    if (this.offline) {
      return;
    }
    const token = this.tokenProvider();
    if (!token) {
      return;
    }
    try {
      const [summary, positions] = await Promise.all([
        accountRealtimeDependencies.fetchAccountSummary(token, { refresh: true }),
        accountRealtimeDependencies.fetchAccountPositions(token, { refresh: true })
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
    this.socketHandle?.send(message);
  }
}
