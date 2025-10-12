import type { AppDispatch } from '@store/index';
import { pushNotification } from '@store/slices/notificationsSlice';
import {
  pushRiskEvent,
  setRiskEvents,
  setRiskFallbackMode,
  setRiskMetrics
} from '@store/slices/riskSlice';
import type { RiskEventItem } from '@features/risk/types';
import {
  fetchRiskEvents,
  fetchRiskMetrics,
  mapRiskEvents,
  mapRiskMetrics
} from './riskApi';
import type { RiskMetricsPayload } from './riskApi';
import { resolveWsUrl } from './config.js';

interface RiskRealtimeClientOptions {
  dispatch: AppDispatch;
  tokenProvider: () => string | null;
  pollIntervalMs?: number;
  eventsLimit?: number;
}

interface WebSocketEnvelope {
  type?: string;
  event?: string;
  payload?: unknown;
  timestamp?: string;
  topics?: string[];
  action?: string;
}

interface RiskEventPayload {
  rule_id: string;
  symbol: string;
  message: string;
  level: string;
  created_at: string;
  metrics?: Record<string, number> | null;
  actions?: Array<{
    action: string;
    symbol: string;
    side?: string | null;
    quantity?: number | null;
    description?: string | null;
  }> | null;
}

const DEFAULT_POLL_INTERVAL = 20000;
const DEFAULT_EVENTS_LIMIT = 30;

const toRiskEvent = (payload: RiskEventPayload): RiskEventItem => ({
  id: `${payload.rule_id}:${payload.created_at}`,
  ruleId: payload.rule_id,
  symbol: payload.symbol,
  level: payload.level,
  message: payload.message,
  createdAt: payload.created_at,
  metrics: payload.metrics ?? null,
  actions: Array.isArray(payload.actions)
    ? payload.actions.map((action) => ({
        action: action.action,
        symbol: action.symbol,
        side: action.side ?? null,
        quantity: action.quantity ?? null,
        description: action.description ?? null
      }))
    : []
});

const toNotificationSeverity = (level: string): 'info' | 'warning' | 'error' => {
  switch (level) {
    case 'critical':
    case 'error':
      return 'error';
    case 'warning':
      return 'warning';
    default:
      return 'info';
  }
};

export class RiskRealtimeClient {
  private readonly dispatch: AppDispatch;
  private readonly tokenProvider: () => string | null;
  private readonly pollIntervalMs: number;
  private readonly eventsLimit: number;
  private websocket: WebSocket | null = null;
  private reconnectTimer: number | null = null;
  private pollTimer: number | null = null;
  private pollingPromise: Promise<void> | null = null;
  private started = false;

  constructor(options: RiskRealtimeClientOptions) {
    this.dispatch = options.dispatch;
    this.tokenProvider = options.tokenProvider;
    this.pollIntervalMs = options.pollIntervalMs ?? DEFAULT_POLL_INTERVAL;
    this.eventsLimit = options.eventsLimit ?? DEFAULT_EVENTS_LIMIT;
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
    this.stopPolling();
    if (this.websocket) {
      this.websocket.close();
      this.websocket = null;
    }
  }

  private openSocket() {
    const token = this.tokenProvider();
    if (!token) {
      this.dispatch(setRiskFallbackMode('http-polling'));
      this.startPolling();
      return;
    }

    const url = new URL(resolveWsUrl('/ws/events'));
    url.searchParams.set('token', token);
    const socket = new WebSocket(url.toString());
    this.websocket = socket;

    socket.onopen = () => {
      this.dispatch(setRiskFallbackMode('websocket'));
      this.stopPolling();
      this.send({ action: 'subscribe', topics: ['risk.alert', 'risk.metric'] });
    };

    socket.onmessage = (event) => {
      this.handleMessage(event.data);
    };

    socket.onerror = () => {
      socket.close();
    };

    socket.onclose = () => {
      this.websocket = null;
      if (this.started) {
        this.scheduleReconnect();
      }
      this.dispatch(setRiskFallbackMode('http-polling'));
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

  private handleMessage(raw: string) {
    try {
      const payload: WebSocketEnvelope = JSON.parse(raw);
      if (payload.type === 'event' && payload.event) {
        this.handleEvent(payload.event, payload.payload);
      }
    } catch (error) {
      console.warn('无法解析风控推送：', raw, error);
    }
  }

  private handleEvent(event: string, payload: unknown) {
    if (event === 'risk.alert') {
      this.handleAlert(payload as RiskEventPayload);
      return;
    }
    if (event === 'risk.metric') {
      this.handleMetric(payload);
    }
  }

  private handleAlert(payload: RiskEventPayload | undefined) {
    if (!payload) {
      return;
    }
    const event = toRiskEvent(payload);
    this.dispatch(pushRiskEvent(event));
    this.dispatch(
      pushNotification({
        id: event.id,
        severity: toNotificationSeverity(event.level),
        title: `风险告警 · ${event.symbol}`,
        message: event.message,
        timestamp: event.createdAt
      })
    );
  }

  private handleMetric(payload: unknown) {
    if (!payload) {
      return;
    }
    try {
      const summary = mapRiskMetrics(payload as RiskMetricsPayload);
      this.dispatch(setRiskMetrics(summary));
    } catch (error) {
      console.warn('解析风险指标推送失败：', error);
    }
  }

  private startPolling() {
    if (this.pollTimer || !this.started) {
      return;
    }
    this.dispatch(setRiskFallbackMode('http-polling'));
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
      const [metricsPayload, eventsPayload] = await Promise.all([
        fetchRiskMetrics(token),
        fetchRiskEvents(token, { limit: this.eventsLimit })
      ]);
      const metrics = mapRiskMetrics(metricsPayload);
      const events = mapRiskEvents(eventsPayload.items ?? []);
      this.dispatch(setRiskMetrics(metrics));
      this.dispatch(setRiskEvents(events));
    } catch (error) {
      console.warn('轮询风控数据失败：', error);
    }
  }

  private send(message: Record<string, unknown>) {
    if (!this.websocket || this.websocket.readyState !== WebSocket.OPEN) {
      return;
    }
    this.websocket.send(JSON.stringify(message));
  }
}
