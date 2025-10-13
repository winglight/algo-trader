import type { AppDispatch } from '@store/index';
import {
  setFallbackMode,
  setMarketAvailability,
  setMarketKlineSnapshot,
  setTickerSnapshot,
  updateDepthSnapshot,
  upsertMarketBar
} from '@store/slices/marketSlice';
import { logout } from '@store/slices/authSlice';
import {
  normalizeBarEventPayload,
  normalizeDepthPayload,
  normalizeTickerPayload,
  type NormalizeBarEventContext,
  type NormalizedBarEvent
} from './marketNormalization';
import { loadMarketSnapshot, resolveAggregationWindow } from './marketApi';
import {
  isAuthenticationFailureCloseEvent,
  subscribeWebSocket,
  type WebSocketSubscription
} from './websocketHub';

export {
  normalizeBarEventPayload,
  normalizeDepthPayload,
  normalizeTickerPayload
};
export type { NormalizeBarEventContext, NormalizedBarEvent };

interface MarketRealtimeClientOptions {
  dispatch: AppDispatch;
  tokenProvider: () => string | null;
  symbolProvider: () => string | null;
  timeframeProvider: () => string | null;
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

const DEFAULT_POLL_INTERVAL = 20000;

export class MarketRealtimeClient {
  private readonly dispatch: AppDispatch;
  private readonly tokenProvider: () => string | null;
  private readonly symbolProvider: () => string | null;
  private readonly timeframeProvider: () => string | null;
  private readonly pollIntervalMs: number;
  private socketHandle: WebSocketSubscription | null = null;
  private pollTimer: number | null = null;
  private pollingPromise: Promise<void> | null = null;
  private started = false;
  private lastSubscribedSymbol: string | null = null;
  private lastSubscribedTimeframe: string | null = null;

  constructor(options: MarketRealtimeClientOptions) {
    this.dispatch = options.dispatch;
    this.tokenProvider = options.tokenProvider;
    this.symbolProvider = options.symbolProvider;
    this.timeframeProvider = options.timeframeProvider;
    this.pollIntervalMs = options.pollIntervalMs ?? DEFAULT_POLL_INTERVAL;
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
    this.stopPolling();
    this.socketHandle?.dispose();
    this.socketHandle = null;
    this.lastSubscribedSymbol = null;
    this.lastSubscribedTimeframe = null;
  }

  private openSocket() {
    const token = this.tokenProvider();
    if (!token) {
      this.dispatch(setFallbackMode('http-polling'));
      this.startPolling();
      return;
    }
    const symbolName = this.symbolProvider() ?? undefined;
    const connectionName = symbolName && symbolName.trim() ? symbolName.trim() : 'ws';
    this.socketHandle?.dispose();
    this.socketHandle = subscribeWebSocket({
      name: connectionName,
      tokenProvider: this.tokenProvider,
      onOpen: () => {
        this.dispatch(setFallbackMode('websocket'));
        this.stopPolling();
        this.subscribeToTopics({ force: true });
      },
      onMessage: (data) => {
        this.handleMessage(data);
      },
      onError: () => {
        this.dispatch(setFallbackMode('http-polling'));
        this.startPolling();
      },
      onClose: (event) => {
        if (isAuthenticationFailureCloseEvent(event)) {
          this.dispatch(logout());
          return;
        }
        this.dispatch(setFallbackMode('http-polling'));
        if (this.started) {
          this.startPolling();
        }
      }
    });
  }

  refreshSubscription() {
    this.subscribeToTopics({ force: false });
  }

  private startPolling() {
    if (this.pollTimer || !this.started) {
      return;
    }
    this.dispatch(setFallbackMode('http-polling'));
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
    const symbol = this.symbolProvider();
    const timeframe = this.timeframeProvider();
    if (!token || !symbol || !timeframe) {
      return;
    }
    try {
      const snapshot = await loadMarketSnapshot(token, {
        symbol,
        timeframe,
        refreshAvailability: false
      });
      if (snapshot.kline) {
        this.dispatch(setMarketKlineSnapshot(snapshot.kline));
      }
      this.dispatch(setMarketAvailability(snapshot.availability ?? null));
      this.dispatch(setTickerSnapshot(snapshot.ticker ?? null));
    } catch (error) {
      console.warn('轮询行情数据失败：', error);
    }
  }

  private handleMessage(raw: string) {
    try {
      const payload: WebSocketEventPayload = JSON.parse(raw);
      switch (payload.type) {
        case 'event':
          this.handleEvent(payload);
          break;
        case 'ack':
          // no-op
          break;
        default:
          break;
      }
    } catch (error) {
      console.warn('无法解析行情 WebSocket 消息：', raw, error);
    }
  }

  private handleEvent(payload: WebSocketEventPayload) {
    if (!payload.event) {
      return;
    }
    switch (payload.event) {
      case 'market.depth':
      case 'market.dom':
        this.handleDepthUpdate(payload.payload);
        break;
      case 'market.ticker':
        this.handleTickerUpdate(payload.payload);
        break;
      case 'market.bar':
        this.handleBarUpdate(payload.payload);
        break;
      default:
        break;
    }
  }

  private handleDepthUpdate(data: unknown) {
    const targetSymbol = this.symbolProvider();
    const snapshot = normalizeDepthPayload(data, targetSymbol);
    if (snapshot) {
      this.dispatch(updateDepthSnapshot(snapshot));
    }
  }

  private handleTickerUpdate(data: unknown) {
    const targetSymbol = this.symbolProvider();
    const ticker = normalizeTickerPayload(data, targetSymbol);
    if (ticker) {
      this.dispatch(setTickerSnapshot(ticker));
    }
  }

  private handleBarUpdate(data: unknown) {
    const symbol = this.symbolProvider();
    const timeframe = this.timeframeProvider();
    const window = resolveAggregationWindow(timeframe ?? null);
    const normalized = normalizeBarEventPayload(data, {
      symbol,
      timeframe,
      intervalSeconds: window.intervalSeconds,
      durationSeconds: window.durationSeconds
    });
    if (!normalized) {
      return;
    }
    if (normalized.snapshot) {
      this.dispatch(setMarketKlineSnapshot(normalized.snapshot));
    }
    if (normalized.bar) {
      this.dispatch(
        upsertMarketBar({
          bar: normalized.bar,
          symbol: normalized.symbol ?? symbol,
          timeframe: normalized.timeframe ?? timeframe,
          intervalSeconds: normalized.intervalSeconds,
          durationSeconds: normalized.durationSeconds
        })
      );
    }
  }

  private send(message: Record<string, unknown>) {
    this.socketHandle?.send(message);
  }

  private subscribeToTopics({ force }: { force: boolean }) {
    const handle = this.socketHandle;
    if (!handle?.isOpen()) {
      return;
    }

    const topics = Array.from(
      new Set(['market.dom', 'market.depth', 'market.ticker', 'market.bar'])
    );
    if (!topics.length) {
      return;
    }

    const rawSymbol = this.symbolProvider();
    const symbol = typeof rawSymbol === 'string' ? rawSymbol.trim() : '';
    const normalizedSymbol = symbol || null;
    const rawTimeframe = this.timeframeProvider();
    const timeframe = typeof rawTimeframe === 'string' ? rawTimeframe.trim() : '';
    const normalizedTimeframe = timeframe || null;

    if (
      !force &&
      normalizedSymbol === this.lastSubscribedSymbol &&
      normalizedTimeframe === this.lastSubscribedTimeframe
    ) {
      return;
    }

    const payload: Record<string, unknown> = {
      action: 'subscribe',
      topics
    };
    if (normalizedSymbol) {
      payload.symbol = normalizedSymbol;
    }
    if (normalizedTimeframe) {
      payload.timeframe = normalizedTimeframe;
    }

    const sent = handle.send(payload);
    if (sent) {
      this.lastSubscribedSymbol = normalizedSymbol;
      this.lastSubscribedTimeframe = normalizedTimeframe;
    }
  }
}
