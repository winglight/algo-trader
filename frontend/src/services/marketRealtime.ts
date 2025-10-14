import type { AppDispatch } from '@store/index';
import type { MarketAvailability, MarketKlineSnapshot } from '@features/dashboard/types';

import {
  resetMarketSubscription,
  setFallbackMode,
  setMarketAvailability,
  setMarketKlineSnapshot,
  setMarketSubscriptionFailed,
  setMarketSubscriptionPending,
  setMarketSubscriptionReady,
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
import {
  loadMarketSnapshot,
  resolveAggregationWindow,
  mapMarketBar,
  startMarketSubscription,
  type MarketDataBarPayload,
  type MarketSubscriptionResponsePayload,
  MarketApiError
} from './marketApi';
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
  topic?: string;
  channel?: string;
  payload?: unknown;
  data?: unknown;
  topics?: string[];
  timestamp?: string;
  action?: string;
}

interface SubscriptionAckPayload extends WebSocketEventPayload {
  symbol?: string | null;
  timeframe?: string | null;
  subscriptionId?: string | null;
  subscription_id?: string | null;
  metadata?: Record<string, unknown> | null;
  capabilities?: Record<string, unknown> | null;
  snapshot?: Record<string, unknown> | null;
  snapshots?: Record<string, unknown> | unknown[] | null;
  error?: unknown;
  ok?: boolean;
  success?: boolean;
  status?: string;
  message?: string;
}

const DEFAULT_SUBSCRIPTION_TOPICS = [
  'market.dom',
  'market.depth',
  'market.ticker',
  'market.bar'
] as const;

const DEFAULT_POLL_INTERVAL = 20000;
const LOG_PREFIX = '[MarketRealtime]';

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
  private httpSubscriptionTask: Promise<void> | null = null;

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
    this.log('connect requested');
    this.openSocket();
  }

  async disconnect() {
    this.started = false;
    this.log('disconnect requested');
    this.stopPolling();
    this.socketHandle?.dispose();
    this.socketHandle = null;
    this.lastSubscribedSymbol = null;
    this.lastSubscribedTimeframe = null;
    this.dispatch(resetMarketSubscription());
  }

  private openSocket() {
    const token = this.tokenProvider();
    if (!token) {
      this.log('no token available, falling back to HTTP polling');
      this.dispatch(resetMarketSubscription());
      this.dispatch(setFallbackMode('http-polling'));
      this.startPolling();
      return;
    }
    const symbolName = this.symbolProvider() ?? undefined;
    const connectionName = symbolName && symbolName.trim() ? symbolName.trim() : 'ws';
    this.socketHandle?.dispose();
    this.log('opening WebSocket connection', { connectionName, symbolName });
    this.socketHandle = subscribeWebSocket({
      name: connectionName,
      tokenProvider: this.tokenProvider,
      onOpen: () => {
        this.log('WebSocket opened');
        this.dispatch(setFallbackMode('websocket'));
        this.stopPolling();
        this.subscribeToTopics({ force: true });
      },
      onMessage: (data) => {
        this.log('WebSocket message received', { raw: data });
        this.handleMessage(data);
      },
      onError: () => {
        this.warn('WebSocket error encountered, switching to polling');
        this.dispatch(setFallbackMode('http-polling'));
        this.startPolling();
      },
      onClose: (event) => {
        this.warn('WebSocket closed', event);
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
    this.log('starting HTTP polling loop');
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
      this.log('stopped HTTP polling loop');
    }
  }

  private async pollOnce() {
    const token = this.tokenProvider();
    const symbol = this.symbolProvider();
    const timeframe = this.timeframeProvider();
    if (!token || !symbol || !timeframe) {
      this.log('skipping HTTP poll due to missing parameters', { tokenPresent: Boolean(token), symbol, timeframe });
      return;
    }
    try {
      this.log('polling latest market snapshot', { symbol, timeframe });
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
      this.warn('轮询行情数据失败：', error);
    }
  }

  private handleMessage(raw: string) {
    try {
      const payload: WebSocketEventPayload = JSON.parse(raw);
      this.log('parsed WebSocket payload', {
        type: payload.type,
        action: payload.action,
        event: payload.event ?? payload.topic ?? payload.channel,
        hasPayload:
          payload.payload != null || payload.data != null || (payload as SubscriptionAckPayload).snapshots != null
      });
      switch (payload.type) {
        case 'event':
          this.handleEvent(payload);
          break;
        case 'ack':
          void this.handleAck(payload);
          break;
        default:
          this.log('ignoring unsupported WebSocket message type', payload.type);
          break;
      }
    } catch (error) {
      this.warn('无法解析行情 WebSocket 消息：', raw, error);
    }
  }

  private async handleAck(payload: WebSocketEventPayload) {
    if (!payload.action) {
      return;
    }
    const ack = payload as SubscriptionAckPayload;
    this.log('processing WebSocket ACK', {
      action: ack.action,
      topics: ack.topics,
      symbol: ack.symbol,
      timeframe: ack.timeframe
    });
    switch (payload.action) {
      case 'subscribe':
        await this.handleSubscribeAck(ack);
        break;
      case 'unsubscribe':
        this.dispatch(resetMarketSubscription());
        this.log('subscription reset after unsubscribe ACK');
        break;
      default:
        this.log('ignoring ACK for unsupported action', payload.action);
        break;
    }
  }

  private async handleSubscribeAck(payload: SubscriptionAckPayload) {
    const topics = this.normalizeTopics(payload.topics);
    const symbol = this.normalizeOptionalString(payload.symbol);
    const timeframe = this.normalizeOptionalString(payload.timeframe);
    const subscriptionId = this.extractSubscriptionId(payload);
    const capabilities = this.extractCapabilities(payload);
    const errorMessage = this.extractAckError(payload);
    if (errorMessage) {
      this.warn('subscription ACK contained error', errorMessage);
      this.dispatch(
        setMarketSubscriptionFailed({
          error: errorMessage,
          symbol,
          timeframe
        })
      );
      this.dispatch(setFallbackMode('http-polling'));
      this.startPolling();
      this.lastSubscribedSymbol = null;
      this.lastSubscribedTimeframe = null;
      return;
    }

    const effectiveSymbol = symbol ?? this.lastSubscribedSymbol;
    const effectiveTimeframe = timeframe ?? this.lastSubscribedTimeframe;

    if (symbol) {
      this.lastSubscribedSymbol = symbol;
    }
    if (timeframe) {
      this.lastSubscribedTimeframe = timeframe;
    }

    const resolvedTopics = topics.length ? topics : this.getDefaultTopics();

    this.dispatch(
      setMarketSubscriptionReady({
        id: subscriptionId,
        symbol: effectiveSymbol ?? null,
        timeframe: effectiveTimeframe ?? null,
        topics: resolvedTopics,
        capabilities
      })
    );
    this.log('subscription ready', {
      subscriptionId,
      topics: resolvedTopics,
      symbol: effectiveSymbol,
      timeframe: effectiveTimeframe,
      capabilities
    });
    this.dispatch(setFallbackMode('websocket'));
    this.stopPolling();

    const snapshot = this.resolveAckSnapshot(payload);
    if (snapshot) {
      this.log('applying ACK snapshot', { keys: Object.keys(snapshot) });
    } else {
      this.log('ACK snapshot missing');
    }
    this.applyAckSnapshot(snapshot);

    if (!subscriptionId && effectiveSymbol) {
      this.log('subscription ID missing from ACK, ensuring HTTP subscription');
      await this.ensureHttpSubscription({
        symbol: effectiveSymbol,
        timeframe: effectiveTimeframe ?? null,
        topics: resolvedTopics
      });
    }
  }

  private getDefaultTopics(): string[] {
    return Array.from(new Set(DEFAULT_SUBSCRIPTION_TOPICS));
  }

  private normalizeTopics(topics: unknown): string[] {
    if (!Array.isArray(topics)) {
      return [];
    }
    return topics
      .filter((item): item is string => typeof item === 'string')
      .map((item) => item.trim())
      .filter((item) => item.length > 0);
  }

  private normalizeOptionalString(value: unknown): string | null {
    if (typeof value === 'string') {
      const trimmed = value.trim();
      if (trimmed) {
        return trimmed;
      }
    }
    return null;
  }

  private extractSubscriptionId(payload: SubscriptionAckPayload): string | null {
    const candidates: unknown[] = [payload.subscriptionId, payload.subscription_id];
    if (this.isRecord(payload.metadata)) {
      const metadata = payload.metadata;
      candidates.push(metadata.subscriptionId);
      candidates.push(metadata.subscription_id);
      candidates.push(metadata.id);
      if (this.isRecord(metadata.subscription)) {
        const nested = metadata.subscription as Record<string, unknown>;
        candidates.push(nested.id);
        candidates.push(nested.subscriptionId);
        candidates.push(nested.subscription_id);
      }
    }
    if (this.isRecord(payload.snapshots)) {
      const snapshots = payload.snapshots as Record<string, unknown>;
      candidates.push(snapshots.subscriptionId);
      candidates.push(snapshots.subscription_id);
      candidates.push(snapshots.id);
      if (this.isRecord(snapshots.subscription)) {
        const nested = snapshots.subscription as Record<string, unknown>;
        candidates.push(nested.id);
        candidates.push(nested.subscriptionId);
        candidates.push(nested.subscription_id);
      }
    }
    if (this.isRecord(payload.payload)) {
      const nestedPayload = payload.payload as Record<string, unknown>;
      candidates.push(nestedPayload.subscriptionId);
      candidates.push(nestedPayload.subscription_id);
      candidates.push(nestedPayload.id);
      if (this.isRecord(nestedPayload.snapshots)) {
        const nestedSnapshots = nestedPayload.snapshots as Record<string, unknown>;
        candidates.push(nestedSnapshots.subscriptionId);
        candidates.push(nestedSnapshots.subscription_id);
        candidates.push(nestedSnapshots.id);
        if (this.isRecord(nestedSnapshots.subscription)) {
          const nested = nestedSnapshots.subscription as Record<string, unknown>;
          candidates.push(nested.id);
          candidates.push(nested.subscriptionId);
          candidates.push(nested.subscription_id);
        }
      }
    }
    for (const candidate of candidates) {
      if (typeof candidate === 'string') {
        const trimmed = candidate.trim();
        if (trimmed) {
          return trimmed;
        }
      }
    }
    return null;
  }

  private extractCapabilities(payload: SubscriptionAckPayload): Record<string, unknown> | null {
    if (this.isRecord(payload.capabilities)) {
      return payload.capabilities;
    }
    if (this.isRecord(payload.metadata)) {
      const metadata = payload.metadata as Record<string, unknown>;
      const candidate = metadata.capabilities;
      if (this.isRecord(candidate)) {
        return candidate;
      }
    }
    if (this.isRecord(payload.snapshots)) {
      const snapshots = payload.snapshots as Record<string, unknown>;
      const candidate = snapshots.capabilities;
      if (this.isRecord(candidate)) {
        return candidate;
      }
      if (this.isRecord(snapshots.subscription)) {
        const nested = snapshots.subscription as Record<string, unknown>;
        const nestedCandidate = nested.capabilities;
        if (this.isRecord(nestedCandidate)) {
          return nestedCandidate;
        }
      }
    }
    if (this.isRecord(payload.payload)) {
      const nestedPayload = payload.payload as Record<string, unknown>;
      const candidate = nestedPayload.capabilities;
      if (this.isRecord(candidate)) {
        return candidate;
      }
      if (this.isRecord(nestedPayload.snapshots)) {
        const nestedSnapshots = nestedPayload.snapshots as Record<string, unknown>;
        const nestedCandidate = nestedSnapshots.capabilities;
        if (this.isRecord(nestedCandidate)) {
          return nestedCandidate;
        }
        if (this.isRecord(nestedSnapshots.subscription)) {
          const nestedSubscription = nestedSnapshots.subscription as Record<string, unknown>;
          const subscriptionCandidate = nestedSubscription.capabilities;
          if (this.isRecord(subscriptionCandidate)) {
            return subscriptionCandidate;
          }
        }
      }
    }
    return null;
  }

  private extractAckError(payload: SubscriptionAckPayload): string | null {
    const normalize = (value: unknown): string | null => {
      if (typeof value === 'string') {
        const trimmed = value.trim();
        return trimmed ? trimmed : null;
      }
      if (this.isRecord(value)) {
        const recordValue = value as Record<string, unknown>;
        const keys = ['message', 'error', 'detail'];
        for (const key of keys) {
          if (key in recordValue) {
            const nested = normalize(recordValue[key]);
            if (nested) {
              return nested;
            }
          }
        }
      }
      return null;
    };

    const directError = normalize(payload.error);
    if (directError) {
      return directError;
    }
    if (this.isRecord(payload.payload)) {
      const nestedPayload = payload.payload as Record<string, unknown>;
      const nestedError = normalize(nestedPayload.error);
      if (nestedError) {
        return nestedError;
      }
    }
    if (payload.status === 'error' || payload.ok === false || payload.success === false) {
      if (typeof payload.message === 'string' && payload.message.trim()) {
        return payload.message.trim();
      }
      return '行情订阅创建失败';
    }
    return null;
  }

  private resolveAckSnapshot(payload: SubscriptionAckPayload): Record<string, unknown> | null {
    if (this.isRecord(payload.snapshot)) {
      return payload.snapshot as Record<string, unknown>;
    }
    if (this.isRecord(payload.snapshots)) {
      return payload.snapshots as Record<string, unknown>;
    }

    const candidates: unknown[] = [];

    if (this.isRecord(payload.payload)) {
      const nestedPayload = payload.payload as Record<string, unknown>;
      candidates.push(nestedPayload.snapshot);
      candidates.push(nestedPayload.snapshots);
      if (this.isRecord(nestedPayload.data)) {
        const nestedData = nestedPayload.data as Record<string, unknown>;
        candidates.push(nestedData.snapshot);
        candidates.push(nestedData.snapshots);
      }
    }

    if (this.isRecord(payload.data)) {
      const nestedData = payload.data as Record<string, unknown>;
      candidates.push(nestedData.snapshot);
      candidates.push(nestedData.snapshots);
    }

    if (Array.isArray(payload.snapshots)) {
      candidates.push(...payload.snapshots);
    }

    for (const candidate of candidates) {
      if (this.isRecord(candidate)) {
        return candidate as Record<string, unknown>;
      }
    }

    return null;
  }

  private applyAckSnapshot(snapshot: Record<string, unknown> | null) {
    if (!snapshot) {
      return;
    }
    const depthValue = this.pickSnapshotValue(snapshot, [
      'market.dom',
      'market.depth',
      'depth',
      'dom',
      'depthSnapshot'
    ]);
    if (depthValue !== undefined) {
      this.log('applying depth snapshot from ACK');
      this.handleDepthUpdate(depthValue);
    }
    const tickerValue = this.pickSnapshotValue(snapshot, [
      'market.ticker',
      'ticker',
      'tickerSnapshot'
    ]);
    if (tickerValue !== undefined) {
      this.log('applying ticker snapshot from ACK');
      this.handleTickerUpdate(tickerValue);
    }
    const barValue = this.pickSnapshotValue(snapshot, [
      'market.bar',
      'bar',
      'barSnapshot',
      'latestBar'
    ]);
    if (barValue !== undefined) {
      this.log('applying bar snapshot from ACK');
      this.handleBarUpdate(barValue);
    }
    const historyValue = this.pickSnapshotValue(snapshot, ['historical_bars', 'historicalBars']);
    if (historyValue !== undefined) {
      this.log('applying historical bars snapshot from ACK');
      this.handleHistoricalBarsSnapshot(historyValue);
    }
    const klineValue = this.pickSnapshotValue(snapshot, ['kline', 'klineSnapshot']);
    if (klineValue !== undefined) {
      this.log('applying kline snapshot from ACK');
      this.dispatch(setMarketKlineSnapshot(klineValue as MarketKlineSnapshot | null));
    }
    const availabilityValue = this.pickSnapshotValue(snapshot, ['availability', 'marketAvailability']);
    if (availabilityValue !== undefined) {
      this.log('applying availability snapshot from ACK');
      this.dispatch(setMarketAvailability(availabilityValue as MarketAvailability | null));
    }
  }

  private pickSnapshotValue(snapshot: Record<string, unknown>, keys: string[]): unknown {
    for (const key of keys) {
      if (key in snapshot) {
        return snapshot[key];
      }
    }
    return undefined;
  }

  private isRecord(value: unknown): value is Record<string, unknown> {
    return typeof value === 'object' && value !== null && !Array.isArray(value);
  }

  private handleEvent(payload: WebSocketEventPayload) {
    const eventName = this.resolveEventName(payload);
    if (!eventName) {
      this.log('received event without recognizable name', payload);
      return;
    }
    const eventPayload = this.resolveEventPayload(payload);
    this.log('handling event', { event: eventName });
    switch (eventName) {
      case 'market.depth':
      case 'market.dom':
        this.handleDepthUpdate(eventPayload);
        break;
      case 'market.ticker':
        this.handleTickerUpdate(eventPayload);
        break;
      case 'market.bar':
        this.handleBarUpdate(eventPayload);
        break;
      default:
        this.log('ignoring event for unsupported topic', eventName);
        break;
    }
  }

  private handleDepthUpdate(data: unknown) {
    this.log('received depth payload', { data });
    const targetSymbol = this.symbolProvider();
    const snapshot = normalizeDepthPayload(data, targetSymbol);
    if (snapshot) {
      this.log('dispatching depth snapshot', snapshot);
      this.dispatch(updateDepthSnapshot(snapshot));
    } else {
      this.log('depth payload ignored after normalization');
    }
  }

  private handleTickerUpdate(data: unknown) {
    this.log('received ticker payload', { data });
    const targetSymbol = this.symbolProvider();
    const ticker = normalizeTickerPayload(data, targetSymbol);
    if (ticker) {
      this.log('dispatching ticker snapshot', ticker);
      this.dispatch(setTickerSnapshot(ticker));
    } else {
      this.log('ticker payload ignored after normalization');
    }
  }

  private handleBarUpdate(data: unknown) {
    this.log('received bar payload', { data });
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
      this.log('bar payload ignored after normalization');
      return;
    }
    if (normalized.snapshot) {
      this.log('dispatching kline snapshot from bar payload', normalized.snapshot);
      this.dispatch(setMarketKlineSnapshot(normalized.snapshot));
    }
    if (normalized.bar) {
      this.log('dispatching incremental bar update', normalized.bar);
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

  private handleHistoricalBarsSnapshot(data: unknown) {
    this.log('received historical bars payload', { data });
    if (!Array.isArray(data) || data.length === 0) {
      this.log('historical bars payload empty or invalid');
      return;
    }
    const symbol = this.symbolProvider() ?? '';
    const timeframe = this.timeframeProvider();
    const window = resolveAggregationWindow(timeframe ?? null);
    const bars = data
      .map((item) => mapMarketBar(item as MarketDataBarPayload))
      .filter((bar): bar is ReturnType<typeof mapMarketBar> => Boolean(bar));
    if (!bars.length) {
      this.log('no valid historical bars extracted');
      return;
    }
    this.log('dispatching historical bars snapshot', { count: bars.length });
    this.dispatch(
      setMarketKlineSnapshot({
        symbol,
        timeframe: timeframe ?? '',
        intervalSeconds: window.intervalSeconds,
        durationSeconds: window.durationSeconds,
        bars,
        end: bars[bars.length - 1]?.timestamp ?? null
      })
    );
  }

  private async ensureHttpSubscription(args: {
    symbol: string;
    timeframe: string | null;
    topics: string[];
  }) {
    if (this.httpSubscriptionTask) {
      this.log('HTTP subscription already in progress, reusing task');
      return this.httpSubscriptionTask;
    }
    this.log('ensuring HTTP subscription fallback', args);
    const task = this.startHttpSubscription(args).finally(() => {
      this.httpSubscriptionTask = null;
    });
    this.httpSubscriptionTask = task;
    return task;
  }

  private async startHttpSubscription({
    symbol,
    timeframe,
    topics
  }: {
    symbol: string;
    timeframe: string | null;
    topics: string[];
  }) {
    const token = this.tokenProvider();
    if (!token) {
      return;
    }
    const enableDom = topics.some((topic) => topic === 'market.dom' || topic === 'market.depth');
    const enableTicker = topics.includes('market.ticker');
    const enableBars = topics.includes('market.bar');
    try {
      this.log('starting HTTP market subscription', { symbol, timeframe, topics });
      const response = await startMarketSubscription(token, {
        symbol,
        enable_dom: enableDom,
        enable_ticker: enableTicker,
        enable_bars: enableBars,
        metadata: timeframe ? { timeframe } : undefined
      });
      const subscriptionId =
        typeof response.subscription_id === 'string' && response.subscription_id.trim()
          ? response.subscription_id.trim()
          : null;
      const capabilities: Record<string, unknown> = {
        enable_dom: enableDom,
        enable_ticker: enableTicker,
        enable_bars: enableBars
      };
      this.dispatch(
        setMarketSubscriptionReady({
          id: subscriptionId,
          symbol,
          timeframe,
          topics,
          capabilities
        })
      );
      this.log('HTTP subscription ready', { subscriptionId, topics, symbol, timeframe, capabilities });
      this.dispatch(setFallbackMode('websocket'));
      this.stopPolling();
      const snapshot = this.buildSnapshotFromHttpResponse(response);
      if (snapshot) {
        this.log('applying HTTP subscription snapshot', { keys: Object.keys(snapshot) });
      }
      this.applyAckSnapshot(snapshot);
    } catch (error) {
      let message = '行情订阅创建失败';
      if (error instanceof MarketApiError) {
        message = error.message;
      } else if (error instanceof Error && typeof error.message === 'string') {
        message = error.message;
      }
      this.warn('HTTP subscription failed', message);
      this.dispatch(
        setMarketSubscriptionFailed({
          error: message,
          symbol,
          timeframe
        })
      );
      this.dispatch(setFallbackMode('http-polling'));
      this.startPolling();
    }
  }

  private buildSnapshotFromHttpResponse(
    response: MarketSubscriptionResponsePayload | null | undefined
  ): Record<string, unknown> | null {
    if (!response || typeof response !== 'object') {
      return null;
    }
    const snapshot: Record<string, unknown> = {};
    if (response.latest_dom) {
      snapshot['market.dom'] = response.latest_dom;
      snapshot['market.depth'] = response.latest_dom;
    }
    if (response.latest_ticker) {
      snapshot['market.ticker'] = response.latest_ticker;
    }
    if (response.latest_bar) {
      snapshot['market.bar'] = response.latest_bar;
    }
    if (Array.isArray(response.historical_bars) && response.historical_bars.length) {
      snapshot['historical_bars'] = response.historical_bars;
    }
    return Object.keys(snapshot).length ? snapshot : null;
  }

  private send(message: Record<string, unknown>) {
    this.socketHandle?.send(message);
  }

  private subscribeToTopics({ force }: { force: boolean }) {
    const handle = this.socketHandle;
    if (!handle?.isOpen()) {
      this.log('cannot subscribe to topics because WebSocket is not open');
      return;
    }

    const topics = this.getDefaultTopics();
    if (!topics.length) {
      this.log('no topics available for subscription');
      return;
    }

    const rawSymbol = this.symbolProvider();
    const symbol = typeof rawSymbol === 'string' ? rawSymbol.trim() : '';
    if (!symbol) {
      return;
    }
    const normalizedSymbol = symbol || null;
    const rawTimeframe = this.timeframeProvider();
    const timeframe = typeof rawTimeframe === 'string' ? rawTimeframe.trim() : '';
    const normalizedTimeframe = timeframe || null;

    if (
      !force &&
      normalizedSymbol === this.lastSubscribedSymbol &&
      normalizedTimeframe === this.lastSubscribedTimeframe
    ) {
      this.log('subscription skipped because symbol/timeframe unchanged');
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
      this.log('subscription request sent', { symbol: normalizedSymbol, timeframe: normalizedTimeframe, topics });
      this.dispatch(
        setMarketSubscriptionPending({
          symbol: normalizedSymbol,
          timeframe: normalizedTimeframe,
          topics
        })
      );
      this.lastSubscribedSymbol = normalizedSymbol;
      this.lastSubscribedTimeframe = normalizedTimeframe;
    } else {
      this.warn('failed to send subscription request');
    }
  }

  private resolveEventName(payload: WebSocketEventPayload): string | null {
    const candidates = [payload.event, payload.topic, payload.channel];
    for (const candidate of candidates) {
      if (typeof candidate === 'string') {
        const trimmed = candidate.trim();
        if (trimmed) {
          return trimmed;
        }
      }
    }
    return null;
  }

  private resolveEventPayload(payload: WebSocketEventPayload): unknown {
    if ('payload' in payload) {
      return payload.payload;
    }
    if ('data' in payload) {
      return payload.data;
    }
    return undefined;
  }

  private log(message: string, ...args: unknown[]) {
    if (typeof console !== 'undefined' && typeof console.info === 'function') {
      console.info(`${LOG_PREFIX} ${message}`, ...args);
    }
  }

  private warn(message?: unknown, ...args: unknown[]) {
    if (typeof console !== 'undefined' && typeof console.warn === 'function') {
      console.warn(`${LOG_PREFIX} ${String(message ?? '')}`, ...args);
    }
  }
}
