import type { AppDispatch } from '@store/index';
import {
  setFallbackMode,
  setMarketAvailability,
  setMarketKlineSnapshot,
  setTickerSnapshot,
  updateDepthSnapshot
} from '@store/slices/marketSlice';
import type {
  DepthEntry,
  DepthSnapshot,
  MarketTickerSnapshot
} from '@features/dashboard/types';
import { loadMarketSnapshot } from './marketApi';
import { resolveWsUrl } from './config.js';

type NullableNumber = number | null | undefined;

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

interface DepthPayloadLevel {
  price?: NullableNumber;
  size?: NullableNumber;
}

interface DepthEventPayload {
  symbol?: string;
  bids?: DepthPayloadLevel[];
  asks?: DepthPayloadLevel[];
  mid_price?: NullableNumber;
  spread?: NullableNumber;
  timestamp?: string;
}

interface TickerEventPayload {
  symbol?: string;
  bid?: NullableNumber;
  ask?: NullableNumber;
  last?: NullableNumber;
  last_size?: NullableNumber;
  close?: NullableNumber;
  mid_price?: NullableNumber;
  spread?: NullableNumber;
  timestamp?: string;
}

const DEFAULT_POLL_INTERVAL = 20000;

const toNumber = (value: NullableNumber): number | null => {
  if (typeof value !== 'number') {
    return null;
  }
  if (!Number.isFinite(value)) {
    return null;
  }
  return value;
};

const toDepthEntries = (levels?: DepthPayloadLevel[]): DepthEntry[] => {
  if (!Array.isArray(levels)) {
    return [];
  }
  const result: DepthEntry[] = [];
  for (const level of levels) {
    if (!level || typeof level !== 'object') {
      continue;
    }
    const price = toNumber(level.price);
    const size = toNumber(level.size);
    if (price === null || size === null) {
      continue;
    }
    result.push({ price, size });
  }
  return result;
};

export class MarketRealtimeClient {
  private readonly dispatch: AppDispatch;
  private readonly tokenProvider: () => string | null;
  private readonly symbolProvider: () => string | null;
  private readonly timeframeProvider: () => string | null;
  private readonly pollIntervalMs: number;
  private websocket: WebSocket | null = null;
  private reconnectTimer: number | null = null;
  private pollTimer: number | null = null;
  private pollingPromise: Promise<void> | null = null;
  private started = false;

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
      this.dispatch(setFallbackMode('http-polling'));
      this.startPolling();
      return;
    }

    const url = new URL(resolveWsUrl('/ws/events'));
    url.searchParams.set('token', token);
    const socket = new WebSocket(url.toString());
    this.websocket = socket;

    socket.onopen = () => {
      this.dispatch(setFallbackMode('websocket'));
      this.stopPolling();
      this.send({ action: 'subscribe', topics: ['market.depth', 'market.ticker'] });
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
      this.dispatch(setFallbackMode('http-polling'));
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
        this.handleDepthUpdate(payload.payload);
        break;
      case 'market.ticker':
        this.handleTickerUpdate(payload.payload);
        break;
      default:
        break;
    }
  }

  private handleDepthUpdate(data: unknown) {
    if (!data || typeof data !== 'object') {
      return;
    }
    const payload = data as DepthEventPayload;
    const targetSymbol = this.symbolProvider();
    if (targetSymbol && payload.symbol && payload.symbol !== targetSymbol) {
      return;
    }
    const bids = toDepthEntries(payload.bids).slice(0, 5);
    const asks = toDepthEntries(payload.asks).slice(0, 5);
    if (!bids.length && !asks.length) {
      return;
    }
    const snapshot: DepthSnapshot = {
      bids,
      asks,
      midPrice: toNumber(payload.mid_price),
      spread: toNumber(payload.spread),
      symbol: payload.symbol ?? targetSymbol ?? undefined,
      updatedAt: payload.timestamp ?? new Date().toISOString()
    };
    this.dispatch(updateDepthSnapshot(snapshot));
  }

  private handleTickerUpdate(data: unknown) {
    if (!data || typeof data !== 'object') {
      return;
    }
    const payload = data as TickerEventPayload;
    const targetSymbol = this.symbolProvider();
    if (targetSymbol && payload.symbol && payload.symbol !== targetSymbol) {
      return;
    }
    const bid = toNumber(payload.bid);
    const ask = toNumber(payload.ask);
    const last = toNumber(payload.last);
    const close = toNumber(payload.close);
    const change = last !== null && close !== null ? last - close : null;
    const changePercent = change !== null && close ? (change / close) * 100 : null;
    const ticker: MarketTickerSnapshot = {
      symbol: payload.symbol ?? targetSymbol ?? '',
      bid,
      ask,
      last,
      lastSize: toNumber(payload.last_size),
      close,
      midPrice: toNumber(payload.mid_price),
      spread: toNumber(payload.spread),
      change,
      changePercent,
      updatedAt: payload.timestamp ?? new Date().toISOString()
    };
    this.dispatch(setTickerSnapshot(ticker));
  }

  private send(message: Record<string, unknown>) {
    if (!this.websocket || this.websocket.readyState !== WebSocket.OPEN) {
      return;
    }
    this.websocket.send(JSON.stringify(message));
  }
}
