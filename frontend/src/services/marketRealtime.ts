import type { AppDispatch } from '@store/index';
import type {
  DepthSnapshot,
  MarketAvailability,
  MarketBar,
  MarketKlineSnapshot,
  MarketTickerSnapshot
} from '@features/dashboard/types';
import { extractRootSymbol, normalizePriceByTick } from '@features/dashboard/utils/priceFormatting';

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
import { updatePositionPricing } from '@store/slices/accountSlice';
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
  startMarketSubscription,
  type MarketSubscriptionResponsePayload,
  MarketApiError
} from './marketApi';
const isFiniteNumber = (value: unknown): value is number =>
  typeof value === 'number' && Number.isFinite(value);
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
  durationProvider?: () => number | null;
  pollIntervalMs?: number;
  symbolMetadataProvider?: (symbol: string | null) => { tickSize?: number | null } | null;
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

interface AckSnapshotResult {
  depthApplied: boolean;
  tickerApplied: boolean;
  barApplied: boolean;
  historyApplied: boolean;
}

interface HistoricalBarsContext {
  symbol?: string | null;
  timeframe?: string | null;
  intervalSeconds?: number | null;
  durationSeconds?: number | null;
}

const DEFAULT_SUBSCRIPTION_TOPICS = [
  'market.dom',
  'market.depth',
  'market.ticker',
  'market.bar'
] as const;

const DEFAULT_POLL_INTERVAL = 20000;
const HEARTBEAT_INTERVAL_MS = 10000;
const HEARTBEAT_TIMEOUT_MS = 20000;
const LOG_PREFIX = '[MarketRealtime]';

export class MarketRealtimeClient {
  private readonly dispatch: AppDispatch;
  private readonly tokenProvider: () => string | null;
  private readonly symbolProvider: () => string | null;
  private readonly timeframeProvider: () => string | null;
  private readonly durationProvider?: () => number | null;
  private readonly pollIntervalMs: number;
  private readonly symbolMetadataProvider?: (symbol: string | null) => { tickSize?: number | null } | null;
  private socketHandle: WebSocketSubscription | null = null;
  private pollTimer: number | null = null;
  private pollingPromise: Promise<void> | null = null;
  private started = false;
  private lastSubscribedSymbol: string | null = null;
  private lastSubscribedTimeframe: string | null = null;
  private httpSubscriptionTask: Promise<void> | null = null;
  private lastActivityAt = Date.now();
  private heartbeatTimer: number | null = null;
  private lastSubscribedTopics: string[] = [];

  constructor(options: MarketRealtimeClientOptions) {
    this.dispatch = options.dispatch;
    this.tokenProvider = options.tokenProvider;
    this.symbolProvider = options.symbolProvider;
    this.timeframeProvider = options.timeframeProvider;
    this.durationProvider = options.durationProvider;
    this.pollIntervalMs = options.pollIntervalMs ?? DEFAULT_POLL_INTERVAL;
    this.symbolMetadataProvider = options.symbolMetadataProvider;
    this.lastSubscribedTopics = this.getDefaultTopics();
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
    this.stopHeartbeat();
    this.socketHandle?.dispose();
    this.socketHandle = null;
    this.lastSubscribedSymbol = null;
    this.lastSubscribedTimeframe = null;
    this.lastSubscribedTopics = this.getDefaultTopics();
    this.dispatch(resetMarketSubscription());
  }

  private touchActivity() {
    this.lastActivityAt = Date.now();
  }

  private startHeartbeat() {
    if (this.heartbeatTimer) {
      return;
    }
    this.heartbeatTimer = window.setInterval(() => {
      void this.checkHeartbeat();
    }, HEARTBEAT_INTERVAL_MS);
  }

  private stopHeartbeat() {
    if (this.heartbeatTimer) {
      window.clearInterval(this.heartbeatTimer);
      this.heartbeatTimer = null;
    }
  }

  private async checkHeartbeat() {
    if (!this.started) {
      return;
    }
    const now = Date.now();
    const elapsed = now - this.lastActivityAt;
    if (elapsed < HEARTBEAT_TIMEOUT_MS) {
      return;
    }
    const symbol = this.lastSubscribedSymbol ?? this.symbolProvider();
    if (!symbol) {
      this.lastActivityAt = now;
      return;
    }
    const timeframe = this.lastSubscribedTimeframe ?? this.timeframeProvider();
    const topics = this.lastSubscribedTopics.length ? this.lastSubscribedTopics : this.getDefaultTopics();
    this.log('heartbeat timeout detected, refreshing via HTTP snapshot', {
      inactivityMs: elapsed,
      symbol,
      timeframe,
      topics
    });
    this.lastActivityAt = now;
    await this.ensureHttpSubscription({
      symbol,
      timeframe: timeframe ?? null,
      topics
    });
  }

  private resolveSymbolMetadata(symbol: string | null) {
    if (!this.symbolMetadataProvider) {
      return null;
    }
    try {
      return this.symbolMetadataProvider(symbol) ?? null;
    } catch (error) {
      this.warn('symbolMetadataProvider error', error);
      return null;
    }
  }

  private normalizeRealtimePrice(
    symbol: string | null,
    price: number | null | undefined,
    reference?: number | null,
  ): number | null {
    if (!isFiniteNumber(price)) {
      return null;
    }
    const metadata = this.resolveSymbolMetadata(symbol);
    const normalized =
      normalizePriceByTick(price, symbol ?? undefined, {
        tickSize: metadata?.tickSize ?? undefined,
        reference: reference ?? undefined
      }) ?? price;
    return normalized;
  }

  private normalizeTickerSnapshot(
    ticker: MarketTickerSnapshot,
    fallbackSymbol?: string | null,
  ): MarketTickerSnapshot {
    const hintSymbol = fallbackSymbol ?? null;
    const resolvedSymbol = ticker.symbol ?? hintSymbol ?? this.symbolProvider() ?? '';
    const metadata = this.resolveSymbolMetadata(resolvedSymbol);
    const tickSize = metadata?.tickSize ?? undefined;

    const normalizedLast = normalizePriceByTick(ticker.last, resolvedSymbol, {
      tickSize,
      reference: ticker.close ?? undefined
    });
    const normalizedClose = normalizePriceByTick(ticker.close, resolvedSymbol, {
      tickSize,
      reference: normalizedLast ?? ticker.last ?? undefined
    });
    const reference = normalizedLast ?? normalizedClose ?? undefined;
    const normalizedBid = normalizePriceByTick(ticker.bid, resolvedSymbol, {
      tickSize,
      reference
    });
    const normalizedAsk = normalizePriceByTick(ticker.ask, resolvedSymbol, {
      tickSize,
      reference
    });
    const normalizedMid = normalizePriceByTick(ticker.midPrice, resolvedSymbol, {
      tickSize,
      reference
    });

    const result: MarketTickerSnapshot = {
      ...ticker,
      symbol: resolvedSymbol
    };

    if (normalizedLast != null) {
      result.last = normalizedLast;
    }
    if (normalizedClose != null) {
      result.close = normalizedClose;
    }
    if (normalizedBid != null) {
      result.bid = normalizedBid;
    }
    if (normalizedAsk != null) {
      result.ask = normalizedAsk;
    }
    if (normalizedMid != null) {
      result.midPrice = normalizedMid;
    }

    if (isFiniteNumber(result.bid) && isFiniteNumber(result.ask)) {
      const mid = Number((((result.bid as number) + (result.ask as number)) / 2).toFixed(6));
      result.midPrice = mid;
      result.spread = Number(Math.abs((result.ask as number) - (result.bid as number)).toFixed(6));
    }

    if (isFiniteNumber(result.last) && isFiniteNumber(result.close)) {
      const change = Number(((result.last as number) - (result.close as number)).toFixed(6));
      result.change = change;
      const denominator = Math.abs(result.close as number);
      result.changePercent = denominator > 1e-6 ? Number(((change / (result.close as number)) * 100).toFixed(6)) : null;
    }

    return result;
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
        this.touchActivity();
        this.startHeartbeat();
        this.subscribeToTopics({ force: true });
      },
      onMessage: (data) => {
      this.log('WebSocket message received', { raw: data });
      this.handleMessage(data);
    },
      onError: () => {
        this.warn('WebSocket error encountered, switching to polling');
        this.dispatch(setFallbackMode('http-polling'));
        this.stopHeartbeat();
        this.startPolling();
      },
      onClose: (event) => {
        this.warn('WebSocket closed', event);
        this.stopHeartbeat();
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
      const durationSeconds = this.durationProvider?.() ?? null;
      this.log('polling latest market snapshot', { symbol, timeframe, durationSeconds });
      const snapshot = await loadMarketSnapshot(token, {
        symbol,
        timeframe,
        durationSeconds: durationSeconds ?? undefined,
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
      this.touchActivity();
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
    this.lastSubscribedTopics = resolvedTopics;
    this.log('subscription ready', {
      subscriptionId,
      topics: resolvedTopics,
      symbol: effectiveSymbol,
      timeframe: effectiveTimeframe,
      capabilities
    });
    this.dispatch(setFallbackMode('websocket'));
    this.stopPolling();

    const ackResult = this.ingestAckSnapshot(payload);

    const expectsDepth = this.shouldExpectDepthSnapshot(resolvedTopics, capabilities);
    const expectsBars = this.shouldExpectBarSnapshot(resolvedTopics, capabilities);
    const missingDepthSnapshot = expectsDepth && !ackResult.depthApplied && Boolean(effectiveSymbol);
    const missingBarSnapshot =
      expectsBars && !ackResult.historyApplied && !ackResult.barApplied && Boolean(effectiveSymbol);
    if (missingDepthSnapshot) {
      this.log('ACK 缺少 DOM 快照，继续等待 WebSocket 更新', {
        capabilities,
        topics: resolvedTopics
      });
    }
    if (missingBarSnapshot) {
      this.log('ACK 缺少 K 线快照，继续等待 WebSocket 更新', {
        capabilities,
        topics: resolvedTopics
      });
    }

    const requireHttpSubscription = Boolean(effectiveSymbol && !subscriptionId);
    if (requireHttpSubscription && effectiveSymbol) {
      this.log('ensuring HTTP subscription after ACK', {
        symbol: effectiveSymbol,
        timeframe: effectiveTimeframe,
        topics: resolvedTopics
      });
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

  private ingestAckSnapshot(payload: SubscriptionAckPayload): AckSnapshotResult {
    const snapshot = this.resolveAckSnapshot(payload);
    if (snapshot) {
      this.log('applying ACK snapshot', { keys: Object.keys(snapshot) });
    } else {
      this.log('ACK snapshot missing');
    }
    return this.applyAckSnapshot(snapshot);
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

  private applyAckSnapshot(snapshot: Record<string, unknown> | null): AckSnapshotResult {
    const result: AckSnapshotResult = {
      depthApplied: false,
      tickerApplied: false,
      barApplied: false,
      historyApplied: false
    };
    if (!snapshot) {
      return result;
    }
    const historicalContext = this.buildHistoricalBarsContext(snapshot);
    const depthValue = this.pickSnapshotValue(snapshot, [
      'market.dom',
      'market.depth',
      'depth',
      'dom',
      'depthSnapshot',
      'latest_dom',
      'latestDom'
    ]);
    if (depthValue !== undefined) {
      this.log('applying depth snapshot from ACK');
      this.handleDepthUpdate(depthValue);
      result.depthApplied = true;
    }
    const tickerValue = this.pickSnapshotValue(snapshot, [
      'market.ticker',
      'ticker',
      'tickerSnapshot',
      'latest_ticker',
      'latestTicker'
    ]);
    if (tickerValue !== undefined) {
      this.log('applying ticker snapshot from ACK');
      this.handleTickerUpdate(tickerValue);
      result.tickerApplied = true;
    }
    const historyValue = this.pickSnapshotValue(snapshot, ['historical_bars', 'historicalBars']);
    if (historyValue !== undefined) {
      this.log('applying historical bars snapshot from ACK');
      const applied = this.handleHistoricalBarsSnapshot(historyValue, { ...historicalContext });
      if (applied) {
        result.historyApplied = true;
      }
    }
    const barValue = this.pickSnapshotValue(snapshot, [
      'market.bar',
      'bar',
      'barSnapshot',
      'latestBar',
      'latest_bar'
    ]);
    if (barValue !== undefined) {
      if (!result.historyApplied) {
        this.log('promoting bar snapshot from ACK into historical context');
        const seeded = this.handleHistoricalBarsSnapshot(barValue, { ...historicalContext });
        if (seeded) {
          result.historyApplied = true;
        }
      }
      this.log('applying bar snapshot from ACK');
      this.handleBarUpdate(barValue);
      result.barApplied = true;
    }
    const klineValue = this.pickSnapshotValue(snapshot, ['kline', 'klineSnapshot', 'market.kline']);
    if (klineValue !== undefined) {
      this.log('applying kline snapshot from ACK');
      this.dispatch(setMarketKlineSnapshot(klineValue as MarketKlineSnapshot | null));
    }
    const availabilityValue = this.pickSnapshotValue(snapshot, [
      'availability',
      'marketAvailability',
      'market.availability'
    ]);
    if (availabilityValue !== undefined) {
      this.log('applying availability snapshot from ACK');
      this.dispatch(setMarketAvailability(availabilityValue as MarketAvailability | null));
    }
    return result;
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

  private coerceString(value: unknown): string | null {
    if (typeof value === 'string') {
      const trimmed = value.trim();
      return trimmed ? trimmed : null;
    }
    return null;
  }

  private coerceNumber(value: unknown): number | null {
    if (typeof value === 'number') {
      return Number.isFinite(value) ? value : null;
    }
    if (typeof value === 'string') {
      const trimmed = value.trim();
      if (!trimmed) {
        return null;
      }
      const parsed = Number(trimmed);
      return Number.isFinite(parsed) ? parsed : null;
    }
    return null;
  }

  private applyHistoricalContextFromRecord(
    context: HistoricalBarsContext,
    record: Record<string, unknown>
  ) {
    const symbolCandidate = this.coerceString(record['symbol']);
    if (symbolCandidate && !context.symbol) {
      context.symbol = symbolCandidate;
    }
    const timeframeCandidate =
      this.coerceString(record['timeframe']) ?? this.coerceString(record['time_frame']);
    if (timeframeCandidate && !context.timeframe) {
      context.timeframe = timeframeCandidate;
    }
    const intervalCandidate =
      this.coerceNumber(record['interval_seconds']) ?? this.coerceNumber(record['intervalSeconds']);
    if (intervalCandidate !== null) {
      context.intervalSeconds = intervalCandidate;
    }
    const durationCandidate =
      this.coerceNumber(record['duration_seconds']) ??
      this.coerceNumber(record['durationSeconds']) ??
      this.coerceNumber(record['duration']);
    if (durationCandidate !== null) {
      context.durationSeconds = durationCandidate;
    }
  }

  private buildHistoricalBarsContext(snapshot: Record<string, unknown> | null): HistoricalBarsContext {
    const context: HistoricalBarsContext = {};
    if (snapshot) {
      this.applyHistoricalContextFromRecord(context, snapshot);
      const metadataCandidate = this.pickSnapshotValue(snapshot, ['metadata', 'context']);
      if (this.isRecord(metadataCandidate)) {
        this.applyHistoricalContextFromRecord(context, metadataCandidate as Record<string, unknown>);
      }
    }
    if (!context.symbol) {
      const symbol = this.symbolProvider();
      if (symbol) {
        context.symbol = symbol;
      }
    }
    if (!context.timeframe) {
      const timeframe = this.timeframeProvider();
      if (timeframe) {
        context.timeframe = timeframe;
      }
    }
    const aggregationWindow = resolveAggregationWindow(context.timeframe ?? this.timeframeProvider());
    if (!context.intervalSeconds) {
      context.intervalSeconds = aggregationWindow.intervalSeconds;
    }
    if (!context.durationSeconds) {
      const requestedDuration = this.durationProvider?.();
      context.durationSeconds = requestedDuration ?? aggregationWindow.durationSeconds;
    }
    return context;
  }

  private looksLikeBarRecord(record: Record<string, unknown>): boolean {
    return (
      typeof record['timestamp'] === 'string' &&
      (record['open'] !== undefined ||
        record['close'] !== undefined ||
        record['high'] !== undefined ||
        record['low'] !== undefined)
    );
  }

  private mapHistoricalBar(value: unknown): MarketBar | null {
    if (!this.isRecord(value)) {
      return null;
    }
    const record = value as Record<string, unknown>;
    const timestamp = this.coerceString(record['timestamp']);
    if (!timestamp) {
      return null;
    }
    const open = this.coerceNumber(record['open']) ?? this.coerceNumber(record['close']) ?? 0;
    const high = this.coerceNumber(record['high']) ?? open;
    const low = this.coerceNumber(record['low']) ?? open;
    const close = this.coerceNumber(record['close']) ?? open;
    const volume = this.coerceNumber(record['volume']);
    return {
      timestamp,
      open,
      high: Math.max(high, open, close),
      low: Math.min(low, open, close),
      close,
      volume: volume ?? null
    };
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
      const targetRoot = extractRootSymbol(targetSymbol ?? null);
      const snapshotRoot = extractRootSymbol(snapshot.symbol ?? null);
      if (targetRoot && snapshotRoot && targetRoot !== snapshotRoot) {
        this.log('depth snapshot ignored due to root mismatch', {
          targetSymbol,
          snapshotSymbol: snapshot.symbol
        });
        return;
      }
      const normalizedSnapshot: DepthSnapshot = {
        ...snapshot,
        symbol:
          targetSymbol && snapshotRoot === targetRoot && snapshot.symbol !== targetSymbol
            ? targetSymbol
            : snapshot.symbol ?? targetSymbol ?? undefined
      };
      if (snapshot.symbol && normalizedSnapshot.symbol !== snapshot.symbol) {
        this.log('normalized depth snapshot symbol to match selection', {
          original: snapshot.symbol,
          normalized: normalizedSnapshot.symbol
        });
      }
      this.log('dispatching depth snapshot', normalizedSnapshot);
      this.dispatch(updateDepthSnapshot(normalizedSnapshot));
      const price = this.derivePriceFromDepth(normalizedSnapshot);
      const pricingSymbol = normalizedSnapshot.symbol ?? targetSymbol ?? null;
      if (pricingSymbol && price !== null) {
        this.dispatch(updatePositionPricing({ symbol: pricingSymbol, price }));
      }
    } else {
      this.log('depth payload ignored after normalization');
    }
  }

  private shouldExpectDepthSnapshot(
    topics: string[],
    capabilities: Record<string, unknown> | null
  ): boolean {
    const normalizedTopics = topics.map((topic) => topic.toLowerCase());
    if (normalizedTopics.some((topic) => topic === 'market.dom' || topic === 'market.depth')) {
      return true;
    }
    if (!capabilities) {
      return false;
    }
    const truthy = (value: unknown): boolean => {
      if (typeof value === 'boolean') {
        return value;
      }
      if (typeof value === 'number') {
        return Number.isFinite(value) && value > 0;
      }
      if (typeof value === 'string') {
        const normalized = value.trim().toLowerCase();
        return normalized === 'true' || normalized === '1' || normalized === 'yes';
      }
      if (Array.isArray(value)) {
        return value.some((item) =>
          typeof item === 'string'
            ? item.toLowerCase() === 'market.dom' || item.toLowerCase() === 'market.depth'
            : false
        );
      }
      if (this.isRecord(value)) {
        const recordValue = value as Record<string, unknown>;
        const nestedKeys = [
          'market.dom',
          'market.depth',
          'dom',
          'depth',
          'enable_dom',
          'enable_depth',
          'has_dom',
          'has_depth',
          'supports_dom',
          'supports_depth',
          'topics'
        ];
        for (const key of nestedKeys) {
          if (key in recordValue && truthy(recordValue[key])) {
            return true;
          }
        }
      }
      return false;
    };
    for (const [key, value] of Object.entries(capabilities)) {
      const normalizedKey = key.toLowerCase();
      if (
        normalizedKey === 'market.dom' ||
        normalizedKey === 'market.depth' ||
        normalizedKey === 'dom' ||
        normalizedKey === 'depth' ||
        normalizedKey === 'enable_dom' ||
        normalizedKey === 'enable_depth' ||
        normalizedKey === 'has_dom' ||
        normalizedKey === 'has_depth' ||
        normalizedKey === 'supports_dom' ||
        normalizedKey === 'supports_depth'
      ) {
        if (truthy(value)) {
          return true;
        }
      }
    }
    return false;
  }

  private shouldExpectBarSnapshot(
    topics: string[],
    capabilities: Record<string, unknown> | null
  ): boolean {
    const normalizedTopics = topics.map((topic) => topic.toLowerCase());
    if (
      normalizedTopics.some((topic) =>
        topic === 'market.bar' || topic === 'market.kline' || topic === 'bars' || topic === 'kline'
      )
    ) {
      return true;
    }
    if (!capabilities) {
      return false;
    }
    const truthy = (value: unknown): boolean => {
      if (typeof value === 'boolean') {
        return value;
      }
      if (typeof value === 'number') {
        return Number.isFinite(value) && value > 0;
      }
      if (typeof value === 'string') {
        const normalized = value.trim().toLowerCase();
        return normalized === 'true' || normalized === '1' || normalized === 'yes';
      }
      if (Array.isArray(value)) {
        return value.some((item) =>
          typeof item === 'string'
            ? item.toLowerCase() === 'market.bar' ||
              item.toLowerCase() === 'market.kline' ||
              item.toLowerCase() === 'bars' ||
              item.toLowerCase() === 'kline'
            : false
        );
      }
      if (this.isRecord(value)) {
        const recordValue = value as Record<string, unknown>;
        const nestedKeys = [
          'market.bar',
          'market.kline',
          'bar',
          'bars',
          'kline',
          'historical_bars',
          'historicalBars',
          'enable_bars',
          'enable_bar',
          'has_bars',
          'has_bar',
          'supports_bars',
          'supports_bar',
          'topics'
        ];
        for (const key of nestedKeys) {
          if (key in recordValue && truthy(recordValue[key])) {
            return true;
          }
        }
      }
      return false;
    };
    for (const [key, value] of Object.entries(capabilities)) {
      const normalizedKey = key.toLowerCase();
      if (
        normalizedKey === 'market.bar' ||
        normalizedKey === 'market.kline' ||
        normalizedKey === 'bar' ||
        normalizedKey === 'bars' ||
        normalizedKey === 'kline' ||
        normalizedKey === 'historical_bars' ||
        normalizedKey === 'enable_bars' ||
        normalizedKey === 'has_bars' ||
        normalizedKey === 'supports_bars'
      ) {
        if (truthy(value)) {
          return true;
        }
      }
    }
    return false;
  }

  private handleTickerUpdate(data: unknown) {
    this.log('received ticker payload', { data });
    const targetSymbol = this.symbolProvider();
    const ticker = normalizeTickerPayload(data, targetSymbol);
    if (ticker) {
      const normalizedTicker = this.normalizeTickerSnapshot(ticker, targetSymbol);
      this.log('dispatching ticker snapshot', normalizedTicker);
      this.dispatch(setTickerSnapshot(normalizedTicker));
      const price = this.derivePriceFromTicker(normalizedTicker);
      const pricingSymbol = normalizedTicker.symbol ?? ticker.symbol ?? targetSymbol ?? null;
      if (pricingSymbol && price !== null) {
        this.dispatch(updatePositionPricing({ symbol: pricingSymbol, price }));
      }
    } else {
      this.log('ticker payload ignored after normalization');
    }
  }

  private derivePriceFromDepth(snapshot: DepthSnapshot): number | null {
    const mid = this.pickFirstFinite(snapshot.midPrice);
    const symbol = snapshot.symbol ?? this.symbolProvider();
    if (mid !== null) {
      const normalizedMid = this.normalizeRealtimePrice(symbol ?? null, mid, snapshot.midPrice ?? mid);
      if (normalizedMid !== null) {
        return normalizedMid;
      }
    }
    const bestBid = snapshot.bids?.[0]?.price;
    const bestAsk = snapshot.asks?.[0]?.price;
    let candidate: number | null = null;
    if (isFiniteNumber(bestBid) && isFiniteNumber(bestAsk)) {
      candidate = Number(((bestBid + bestAsk) / 2).toFixed(6));
    } else if (isFiniteNumber(bestBid)) {
      candidate = bestBid;
    } else if (isFiniteNumber(bestAsk)) {
      candidate = bestAsk;
    }
    if (candidate === null) {
      return null;
    }
    return this.normalizeRealtimePrice(symbol ?? null, candidate, mid ?? snapshot.midPrice ?? candidate);
  }

  private derivePriceFromTicker(ticker: MarketTickerSnapshot): number | null {
    const bidAskMid =
      isFiniteNumber(ticker.bid) && isFiniteNumber(ticker.ask)
        ? Number(((ticker.bid + ticker.ask) / 2).toFixed(4))
        : null;
    const candidate = this.pickFirstFinite(ticker.last, ticker.midPrice, ticker.close, bidAskMid);
    if (candidate === null) {
      return null;
    }
    return this.normalizeRealtimePrice(ticker.symbol ?? this.symbolProvider(), candidate, ticker.close ?? ticker.midPrice ?? candidate);
  }

  private pickFirstFinite(...values: Array<number | null | undefined>): number | null {
    for (const value of values) {
      if (isFiniteNumber(value)) {
        return value;
      }
    }
    return null;
  }

  private handleBarUpdate(data: unknown) {
    this.log('received bar payload', { data });
    const symbol = this.symbolProvider();
    const timeframe = this.timeframeProvider();
    const window = resolveAggregationWindow(timeframe ?? null);
    const requestedDuration = this.durationProvider?.() ?? null;
    const normalized = normalizeBarEventPayload(data, {
      symbol,
      timeframe,
      intervalSeconds: window.intervalSeconds,
      durationSeconds: requestedDuration ?? window.durationSeconds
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

  private handleHistoricalBarsSnapshot(
    data: unknown,
    baseContext?: HistoricalBarsContext
  ): boolean {
    this.log('received historical bars payload', { data, baseContext });
    const context: HistoricalBarsContext = { ...baseContext };
    const candidates: unknown[] = [];

    const enqueueFromRecord = (record: Record<string, unknown>) => {
      this.applyHistoricalContextFromRecord(context, record);
      const arrayCandidates = [
        record['historical_bars'],
        record['historicalBars'],
        record['bars'],
        record['items']
      ];
      for (const arrayCandidate of arrayCandidates) {
        if (Array.isArray(arrayCandidate)) {
          candidates.push(...arrayCandidate);
        }
      }
      const singleCandidates = [
        record['bar'],
        record['latest_bar'],
        record['latestBar'],
        record['snapshot']
      ];
      for (const singleCandidate of singleCandidates) {
        if (this.isRecord(singleCandidate)) {
          candidates.push(singleCandidate);
        }
      }
      if (!arrayCandidates.some((item) => Array.isArray(item)) && !singleCandidates.some((item) => this.isRecord(item))) {
        if (this.looksLikeBarRecord(record)) {
          candidates.push(record);
        }
      }
      const metadataCandidate = record['metadata'];
      if (this.isRecord(metadataCandidate)) {
        this.applyHistoricalContextFromRecord(context, metadataCandidate as Record<string, unknown>);
        const metadataRecord = metadataCandidate as Record<string, unknown>;
        if (Array.isArray(metadataRecord['bars'])) {
          candidates.push(...(metadataRecord['bars'] as unknown[]));
        }
        if (this.isRecord(metadataRecord['bar'])) {
          candidates.push(metadataRecord['bar'] as Record<string, unknown>);
        }
      }
    };

    if (Array.isArray(data)) {
      candidates.push(...data);
    } else if (this.isRecord(data)) {
      enqueueFromRecord(data);
    } else {
      this.log('historical bars payload empty or invalid');
      return false;
    }

    if (!candidates.length) {
      this.log('no bar candidates discovered in historical payload');
      return false;
    }

    const normalizedBars = candidates
      .map((item) => this.mapHistoricalBar(item))
      .filter((bar): bar is MarketBar => Boolean(bar));

    if (!normalizedBars.length) {
      this.log('no valid historical bars extracted');
      return false;
    }

    const merged = new Map<string, MarketBar>();
    for (const bar of normalizedBars) {
      merged.set(bar.timestamp, bar);
    }
    const orderedBars = Array.from(merged.values()).sort(
      (left, right) => Date.parse(left.timestamp) - Date.parse(right.timestamp)
    );

    const timeframe = context.timeframe ?? this.timeframeProvider();
    const window = resolveAggregationWindow(timeframe ?? null);
    const intervalSeconds = context.intervalSeconds ?? window.intervalSeconds;
    const durationSeconds =
      context.durationSeconds ?? this.durationProvider?.() ?? window.durationSeconds;
    const symbol = context.symbol ?? this.symbolProvider() ?? '';

    this.log('dispatching historical bars snapshot', {
      count: orderedBars.length,
      symbol,
      timeframe
    });

    this.dispatch(
      setMarketKlineSnapshot({
        symbol,
        timeframe: timeframe ?? '',
        intervalSeconds,
        durationSeconds,
        bars: orderedBars,
        end: orderedBars[orderedBars.length - 1]?.timestamp ?? null
      })
    );
    return true;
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
      this.lastSubscribedTopics = topics;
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
      this.lastSubscribedTopics = topics;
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
