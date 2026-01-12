import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import clsx from 'clsx';
import Modal from './Modal';
import styles from './MarketDataModal.module.css';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import type { SymbolInfo } from '@features/dashboard/types';
import { addToast } from '@store/slices/toastSlice';
import {
  fetchMarketDirectory,
  refreshMarketDirectory,
  type MarketDirectoryResult
} from '@services/marketDirectoryApi';
import {
  fetchMarketDataRangesBySymbol,
  requestHistoricalBackfill,
  type HistoricalBackfillJobResponse,
  type HistoricalBackfillJobSummary,
  type MarketDataCoverageResult,
  type MarketDataCoverageStats
} from '@services/marketDataAdminApi';
import {
  subscribeMarketBackfillProgress,
  type MarketBackfillProgressEvent
} from '@services/marketBackfillRealtime';
import type { WebSocketSubscription } from '@services/websocketHub';
import {
  stopMarketSubscription,
  listActiveSubscriptions,
  resubscribeMarketSubscriptions,
  type ActiveSubscriptionSummaryPayload,
  type MarketSubscriptionStreamPayload,
  type MarketSubscriptionStreamSubscriberPayload,
  type MarketSubscriptionStreamType
} from '@services/marketApi';
import {
  setMarketDataSubscriptions,
  setMarketDataSubscriptionsStatus,
  setMarketDataSubscriptionsStreamingEnabled
} from '@store/slices/strategiesSlice';

interface MarketDataModalProps {
  open: boolean;
  onClose: () => void;
}

const STOCK_TYPES = new Set(['STK', 'ETF', 'CFD']);
const FUTURES_TYPES = new Set(['FUT', 'FOP', 'FWD', 'CMDTY']);

const formatTimestamp = (value: string | null | undefined): string => {
  if (!value) {
    return '—';
  }
  const parsed = Date.parse(value);
  if (Number.isNaN(parsed)) {
    return value;
  }
  return new Date(parsed).toLocaleString();
};

const formatRelativeDuration = (value: string | null | undefined): string => {
  if (!value) {
    return '—';
  }
  const parsed = Date.parse(value);
  if (Number.isNaN(parsed)) {
    return '—';
  }
  const now = Date.now();
  if (!Number.isFinite(now)) {
    return '—';
  }
  const diffMs = now - parsed;
  if (!Number.isFinite(diffMs) || diffMs < 0) {
    return '—';
  }
  const totalSeconds = Math.floor(diffMs / 1000);
  if (totalSeconds < 60) {
    return `${totalSeconds} 秒前`;
  }
  const totalMinutes = Math.floor(totalSeconds / 60);
  if (totalMinutes < 60) {
    return `${totalMinutes} 分钟前`;
  }
  const totalHours = Math.floor(totalMinutes / 60);
  if (totalHours < 24) {
    return `${totalHours} 小时前`;
  }
  const totalDays = Math.floor(totalHours / 24);
  return `${totalDays} 天前`;
};

// 安全读取 metadata.source 字段，避免 any 类型
const getMetadataSource = (metadata: unknown): string => {
  if (metadata && typeof metadata === 'object' && !Array.isArray(metadata)) {
    const candidate = (metadata as Record<string, unknown>)['source'];
    if (typeof candidate === 'string' && candidate.trim()) {
      return candidate.trim();
    }
  }
  return '';
};

const formatOwnerId = (value: string | null | undefined): string => {
  if (!value) {
    return '';
  }
  return value;
};

const formatNumber = (value: number | null | undefined): string => {
  if (value == null || Number.isNaN(value)) {
    return '—';
  }
  return value.toLocaleString();
};

const formatBytes = (value: number | null | undefined): string => {
  if (value == null || !Number.isFinite(value)) {
    return '—';
  }
  const thresholds = [
    { unit: 'TB', value: 1024 ** 4 },
    { unit: 'GB', value: 1024 ** 3 },
    { unit: 'MB', value: 1024 ** 2 },
    { unit: 'KB', value: 1024 }
  ];
  for (const threshold of thresholds) {
    if (value >= threshold.value) {
      return `${(value / threshold.value).toFixed(2)} ${threshold.unit}`;
    }
  }
  return `${value.toFixed(0)} B`;
};


type BackfillWindowUnit = 'year' | 'month';

interface BackfillWindow {
  value: number;
  unit: BackfillWindowUnit;
}

const resolveBackfillWindow = (secType: string | null | undefined): BackfillWindow => {
  const fallback: BackfillWindow = { value: 1, unit: 'year' };
  if (!secType) {
    return fallback;
  }
  const normalized = secType.trim().toUpperCase();
  if (STOCK_TYPES.has(normalized)) {
    return { value: 10, unit: 'year' };
  }
  if (FUTURES_TYPES.has(normalized)) {
    return { value: 3, unit: 'month' };
  }
  return fallback;
};

const formatBackfillWindow = (window: BackfillWindow): string => {
  const unitLabel = window.unit === 'year' ? '年' : '个月';
  return `${window.value} ${unitLabel}`;
};

const toTimeframe = (interval: string): string =>
  interval.startsWith('bar_') ? interval : `bar_${interval}`;

const describeDataTypes = (stats: MarketDataCoverageStats | null): string => {
  if (!stats || stats.dataTypes.length === 0) {
    return '未找到对应数据类型';
  }
  return stats.dataTypes.join(', ');
};

const describeSubscriptionTelemetry = (telemetry?: Record<string, unknown>): string => {
  if (!telemetry) {
    return '—';
  }

  const normalizeValue = (value: unknown): string | null => {
    if (typeof value === 'string') {
      const trimmed = value.trim();
      return trimmed ? trimmed : null;
    }
    if (typeof value === 'number' || typeof value === 'boolean') {
      return String(value);
    }
    return null;
  };

  const resolvePreferredKey = (key: string): string | null => normalizeValue(telemetry[key]);

  const preferred =
    resolvePreferredKey('source') ??
    resolvePreferredKey('origin') ??
    resolvePreferredKey('channel');
  if (preferred) {
    return preferred;
  }

  const MAX_LABEL_LENGTH = 80;
  const truncateSummary = (value: string): string => {
    const normalized = value.replace(/\s+/g, ' ').trim();
    if (!normalized) {
      return '—';
    }
    if (normalized.length <= MAX_LABEL_LENGTH) {
      return normalized;
    }
    return `${normalized.slice(0, MAX_LABEL_LENGTH - 1)}…`;
  };

  const fallbackKeys = ['stream', 'status', 'message'];
  for (const key of fallbackKeys) {
    const candidate = resolvePreferredKey(key);
    if (candidate) {
      return truncateSummary(candidate);
    }
  }

  return '—';
};

const normalizeValueForSerialization = (value: unknown): unknown => {
  if (value === null || value === undefined) {
    return value;
  }
  if (Array.isArray(value)) {
    return value.map((entry) => normalizeValueForSerialization(entry));
  }
  if (typeof value === 'object') {
    return Object.keys(value as Record<string, unknown>)
      .sort()
      .reduce<Record<string, unknown>>((acc, key) => {
        acc[key] = normalizeValueForSerialization(
          (value as Record<string, unknown>)[key]
        );
        return acc;
      }, {});
  }
  return value;
};

const serializeRecord = (value?: Record<string, unknown> | null): string => {
  if (!value) {
    return '';
  }
  return JSON.stringify(normalizeValueForSerialization(value));
};

const areSubscribersEqual = (
  left: MarketSubscriptionStreamSubscriberPayload[],
  right: MarketSubscriptionStreamSubscriberPayload[]
): boolean => {
  if (left.length !== right.length) {
    return false;
  }
  for (let index = 0; index < left.length; index += 1) {
    const a = left[index];
    const b = right[index];
    if (
      a.ownerId !== b.ownerId ||
      a.source !== b.source ||
      a.referenceCount !== b.referenceCount ||
      a.name !== b.name ||
      a.subscribedAt !== b.subscribedAt ||
      a.pushedAt !== b.pushedAt ||
      serializeRecord(a.metadata) !== serializeRecord(b.metadata) ||
      serializeRecord(a.features as Record<string, unknown> | null) !==
        serializeRecord(b.features as Record<string, unknown> | null)
    ) {
      return false;
    }
  }
  return true;
};

const toRequestToken = (requestId: string | number | null | undefined): string => {
  if (requestId === null || requestId === undefined) {
    return '';
  }
  return typeof requestId === 'string' ? requestId : String(requestId);
};

const areStreamsEqual = (
  left: MarketSubscriptionStreamPayload[],
  right: MarketSubscriptionStreamPayload[]
): boolean => {
  if (left.length !== right.length) {
    return false;
  }
  for (let index = 0; index < left.length; index += 1) {
    const a = left[index];
    const b = right[index];
    if (
      a.streamType !== b.streamType ||
      (a.subscriptionId ?? '') !== (b.subscriptionId ?? '') ||
      (a.enabled ?? false) !== (b.enabled ?? false) ||
      (a.ownerCount ?? null) !== (b.ownerCount ?? null) ||
      (a.totalReferences ?? null) !== (b.totalReferences ?? null) ||
      toRequestToken(a.requestId ?? null) !== toRequestToken(b.requestId ?? null) ||
      serializeRecord(a.metadata) !== serializeRecord(b.metadata) ||
      serializeRecord(a.features as Record<string, unknown> | null) !==
        serializeRecord(b.features as Record<string, unknown> | null) ||
      !areSubscribersEqual(a.subscribers ?? [], b.subscribers ?? [])
    ) {
      return false;
    }
  }
  return true;
};

const areSubscriptionsEqual = (
  left: ActiveSubscriptionSummaryPayload,
  right: ActiveSubscriptionSummaryPayload
): boolean => {
  if (left === right) {
    return true;
  }
  if (left.subscriptionId !== right.subscriptionId) {
    return false;
  }
  if ((left.symbol ?? '') !== (right.symbol ?? '')) {
    return false;
  }
  if ((left.secType ?? null) !== (right.secType ?? null)) {
    return false;
  }
  return areStreamsEqual(left.streams ?? [], right.streams ?? []);
};

function MarketDataModal({ open, onClose }: MarketDataModalProps) {
  const dispatch = useAppDispatch();
  const token = useAppSelector((state) => state.auth.token);
  const storeSymbols = useAppSelector((state) => state.market.symbols);
  const [activeTab, setActiveTab] = useState<'coverage' | 'subscriptions'>('subscriptions');
  const [symbols, setSymbols] = useState<SymbolInfo[]>([]);
  const [selectedSymbol, setSelectedSymbol] = useState<string>('');
  const [coverage, setCoverage] = useState<MarketDataCoverageResult | null>(null);
  const [loading, setLoading] = useState(false);
  const [directoryLoading, setDirectoryLoading] = useState(false);
  const [backfilling, setBackfilling] = useState(false);
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [selectedInterval, setSelectedInterval] = useState<'1s' | '1m' | '5m'>('1m');
  const [durationYears, setDurationYears] = useState<number>(10);
  const [error, setError] = useState<string | null>(null);
  const {
    items: subscriptionItems,
    status: subscriptionStatus,
    error: subscriptionError,
    updatedAt: subscriptionUpdatedAt,
    telemetry: subscriptionTelemetry,
    streamingEnabled
  } = useAppSelector((state) => state.strategies.marketDataSubscriptions);
  const [backfillJob, setBackfillJob] = useState<HistoricalBackfillJobSummary | null>(null);
  const [backfillJobSymbol, setBackfillJobSymbol] = useState<string>('');
  const [stoppingKey, setStoppingKey] = useState<string | null>(null);
  const [resubscribingKey, setResubscribingKey] = useState<string | null>(null);
  const stopKeyFor = useCallback(
    (
      subscriptionId: string,
      streamType: MarketSubscriptionStreamType,
      ownerId?: string | null
    ) => `${subscriptionId}:${streamType}:${ownerId ?? ''}`,
    []
  );
  const progressSubscriptionRef = useRef<WebSocketSubscription | null>(null);

  const clearProgressSubscription = useCallback(() => {
    if (progressSubscriptionRef.current) {
      progressSubscriptionRef.current.dispose();
      progressSubscriptionRef.current = null;
    }
  }, []);

  useEffect(() => {
    if (!open) {
      return;
    }
    setSymbols(storeSymbols);
  }, [open, storeSymbols]);

  useEffect(() => {
    if (!open) {
      return;
    }
    if (symbols.length === 0 && token) {
      setDirectoryLoading(true);
      void fetchMarketDirectory(token)
        .then((result) => {
          setSymbols(result.symbols);
        })
        .catch((err: unknown) => {
          const message = err instanceof Error ? err.message : '刷新行情目录失败';
          setError(message);
        })
        .finally(() => {
          setDirectoryLoading(false);
        });
    }
  }, [open, symbols.length, token]);

  useEffect(() => {
    if (!open) {
      return;
    }
    if (!symbols.length) {
      setSelectedSymbol('');
      return;
    }
    setSelectedSymbol((previous) => {
      if (previous && symbols.some((item) => item.symbol === previous)) {
        return previous;
      }
      return symbols[0]?.symbol ?? '';
    });
  }, [open, symbols]);

  const currentSymbol = useMemo(
    () => symbols.find((item) => item.symbol === selectedSymbol) ?? null,
    [symbols, selectedSymbol]
  );

  const derivedBackfillWindow = useMemo(
    () => resolveBackfillWindow(currentSymbol?.secType ?? null),
    [currentSymbol?.secType]
  );

  const derivedTimeframeDescription = useMemo(() => {
    const yearsLabel = `${durationYears} 年`;
    if (!currentSymbol?.secType) {
      return `${yearsLabel}（默认窗口）`;
    }
    const recommended = formatBackfillWindow(derivedBackfillWindow);
    return `${yearsLabel}（${currentSymbol.secType} 推荐：${recommended}）`;
  }, [currentSymbol?.secType, derivedBackfillWindow, durationYears]);

  const recommendedWindowHint = useMemo(() => {
    const yearsLabel = `${durationYears} 年`;
    if (!currentSymbol?.secType) {
      return `将尝试补录最近 ${yearsLabel} 数据（默认窗口）`;
    }
    const recommended = formatBackfillWindow(derivedBackfillWindow);
    return `将尝试补录最近 ${yearsLabel} 数据（依据 ${currentSymbol.secType} 推荐：${recommended}）`;
  }, [currentSymbol?.secType, derivedBackfillWindow, durationYears]);

  const progressPercent = useMemo(() => {
    if (!backfillJob) {
      return null;
    }
    const percent = backfillJob.progress?.percent;
    if (typeof percent === 'number' && Number.isFinite(percent)) {
      return Math.max(0, Math.min(100, percent));
    }
    if (backfillJob.executed) {
      return 100;
    }
    return null;
  }, [backfillJob]);

  const progressStatusText = useMemo(() => {
    if (!backfillJob) {
      return '';
    }
    const status = backfillJob.progress?.status;
    if (status && typeof status === 'string') {
      return status;
    }
    return backfillJob.executed ? '已完成' : '等待进度…';
  }, [backfillJob]);

  const progressMessage = useMemo(() => {
    const message = backfillJob?.progress?.message;
    if (typeof message === 'string') {
      const trimmed = message.trim();
      if (trimmed) {
        return trimmed;
      }
    }
    return '';
  }, [backfillJob]);

  const lastRefreshedText = useMemo(
    () => formatTimestamp(coverage?.lastRefreshed ?? null),
    [coverage?.lastRefreshed]
  );

  const confirmButtonLabel = useMemo(() => {
    if (backfillJob) {
      return '等待完成…';
    }
    return backfilling ? '提交中…' : '确认';
  }, [backfillJob, backfilling]);

  const previousSubscriptionsRef = useRef<ActiveSubscriptionSummaryPayload[]>(
    subscriptionItems
  );
  const memoizedSubscriptions = useMemo(() => {
    const previous = previousSubscriptionsRef.current;
    const shouldRetainPrevious =
      subscriptionStatus === 'updating' &&
      subscriptionItems.length === 0 &&
      previous.length > 0;
    if (shouldRetainPrevious) {
      return previous;
    }
    const previousById = new Map(
      previous.map((entry) => [entry.subscriptionId, entry])
    );
    const nextItems = subscriptionItems.map((entry) => {
      const previousEntry = previousById.get(entry.subscriptionId);
      if (previousEntry && areSubscriptionsEqual(previousEntry, entry)) {
        return previousEntry;
      }
      return entry;
    });
    previousSubscriptionsRef.current = nextItems;
    return nextItems;
  }, [subscriptionItems, subscriptionStatus]);

  const mergeSubscriptionLists = useCallback(
    (
      left: ActiveSubscriptionSummaryPayload[],
      right: ActiveSubscriptionSummaryPayload[]
    ): ActiveSubscriptionSummaryPayload[] => {
      const byId = new Map<string, ActiveSubscriptionSummaryPayload>();
      const push = (item: ActiveSubscriptionSummaryPayload) => {
        const existing = byId.get(item.subscriptionId);
        if (!existing) {
          byId.set(item.subscriptionId, { ...item });
          return;
        }
        const merged: ActiveSubscriptionSummaryPayload = { ...existing, ...item };
        const collectStreams = [
          ...(existing.streams ?? []),
          ...(item.streams ?? [])
        ];
        const byType = new Map<string, MarketSubscriptionStreamPayload>();
        for (const st of collectStreams) {
          const typeKey = `${st.streamType}:${st.requestId ?? ''}`;
          const prev = byType.get(typeKey);
          if (!prev) {
            byType.set(typeKey, { ...st, subscribers: [...(st.subscribers ?? [])] });
          } else {
            const enabled = (prev.enabled ?? false) || (st.enabled ?? false);
            const ownerCount = Math.max(prev.ownerCount ?? 0, st.ownerCount ?? 0);
            const totalReferences = Math.max(
              prev.totalReferences ?? 0,
              st.totalReferences ?? 0
            );
            const uniq = new Map<string, MarketSubscriptionStreamSubscriberPayload>();
            for (const s of [...(prev.subscribers ?? []), ...(st.subscribers ?? [])]) {
              const k = `${s.stream}|${s.ownerId}|${s.source ?? ''}`;
              if (!uniq.has(k)) uniq.set(k, s);
            }
            byType.set(typeKey, {
              ...prev,
              enabled,
              ownerCount,
              totalReferences,
              subscribers: Array.from(uniq.values())
            });
          }
        }
        merged.streams = Array.from(byType.values());
        byId.set(item.subscriptionId, merged);
      };
      for (const item of left) push(item);
      for (const item of right) push(item);
      const list = Array.from(byId.values());
      list.sort((a, b) => {
        const sym = (a.symbol ?? '').localeCompare(b.symbol ?? '');
        if (sym !== 0) return sym;
        return a.subscriptionId.localeCompare(b.subscriptionId);
      });
      return list;
    },
    []
  );

  const streamCounts = useMemo(() => {
    const counts = { dom: 0, bars: 0, ticker: 0 };
    for (const item of memoizedSubscriptions) {
      const streams = Array.isArray(item.streams) ? item.streams : [];
      for (const stream of streams) {
        if (stream.streamType === 'dom') {
          counts.dom += 1;
        } else if (stream.streamType === 'bars') {
          counts.bars += 1;
        } else if (stream.streamType === 'ticker') {
          counts.ticker += 1;
        }
      }
    }
    return counts;
  }, [memoizedSubscriptions]);

  const subscriptionRows = useMemo(() => {
    type Row = {
      key: string;
      symbol: string;
      stream: MarketSubscriptionStreamPayload;
      streamType: MarketSubscriptionStreamPayload['streamType'];
      subscriber: MarketSubscriptionStreamSubscriberPayload | null;
    };
    const rows: Row[] = [];
    const seen = new Set<string>();
    const normalizeToken = (value: string | null | undefined): string => {
      if (value == null) {
        return '';
      }
      if (typeof value === 'string') {
        return value.trim();
      }
      return String(value).trim();
    };

    const buildSubscriberKey = (
      subscriber: MarketSubscriptionStreamSubscriberPayload | null,
      stream: MarketSubscriptionStreamPayload
    ): string => {
      if (!subscriber) {
        return '__empty_subscriber__';
      }
      const subscriberSource =
        normalizeToken(subscriber.source ?? null) ||
        normalizeToken(getMetadataSource(subscriber.metadata ?? null) || '') ||
        normalizeToken(getMetadataSource(stream.metadata));
      const subscriberName = normalizeToken(subscriber.name ?? null);
      const subscriberSubscribedAt = normalizeToken(subscriber.subscribedAt ?? null);
      const subscriberStreamTag = normalizeToken(subscriber.stream ?? null);
      const tokens = [
        subscriberSource,
        subscriberName,
        subscriberSubscribedAt,
        subscriberStreamTag
      ].filter((token) => token);
      if (tokens.length === 0) {
        return '__anonymous_subscriber__';
      }
      return tokens.join('#');
    };

    for (const item of memoizedSubscriptions) {
      const streams = Array.isArray(item.streams) ? item.streams : [];
      for (const stream of streams) {
        const subscriptionIdForStream = stream.subscriptionId || item.subscriptionId;
        const requestToken = stream.requestId != null ? String(stream.requestId).trim() : '';
        if (!stream.subscribers.length) {
          const key = `${item.symbol}:${subscriptionIdForStream}:${stream.streamType}:__empty__:${requestToken}`;
          if (seen.has(key)) {
            continue;
          }
          rows.push({
            key,
            symbol: item.symbol,
            stream: { ...stream, subscriptionId: subscriptionIdForStream },
            streamType: stream.streamType,
            subscriber: null
          });
          seen.add(key);
          continue;
        }
        for (const subscriber of stream.subscribers) {
          const ownerToken = subscriber.ownerId ?? '';
          const subscriberDiscriminator = buildSubscriberKey(subscriber, stream);
          const key = `${item.symbol}:${subscriptionIdForStream}:${stream.streamType}:${ownerToken}:${requestToken}:${subscriberDiscriminator}`;
          if (seen.has(key)) {
            continue;
          }
          rows.push({
            key,
            symbol: item.symbol,
            stream: { ...stream, subscriptionId: subscriptionIdForStream },
            streamType: stream.streamType,
            subscriber
          });
          seen.add(key);
        }
      }
    }
    rows.sort((a, b) => {
      const symbolCompare = a.symbol.localeCompare(b.symbol);
      if (symbolCompare !== 0) {
        return symbolCompare;
      }
      const streamCompare = a.streamType.localeCompare(b.streamType);
      if (streamCompare !== 0) {
        return streamCompare;
      }
      const ownerA = a.subscriber?.ownerId ?? '';
      const ownerB = b.subscriber?.ownerId ?? '';
      const ownerCompare = ownerA.localeCompare(ownerB);
      if (ownerCompare !== 0) {
        return ownerCompare;
      }
      const reqA = a.stream.requestId != null ? String(a.stream.requestId) : '';
      const reqB = b.stream.requestId != null ? String(b.stream.requestId) : '';
      if (reqA !== reqB) {
        return reqA.localeCompare(reqB);
      }
      const srcA = (a.subscriber?.source ?? '') || getMetadataSource(a.stream.metadata) || '';
      const srcB = (b.subscriber?.source ?? '') || getMetadataSource(b.stream.metadata) || '';
      return String(srcA).localeCompare(String(srcB));
    });
    return rows;
  }, [memoizedSubscriptions]);

  const formatStreamLabel = useCallback((stream: MarketSubscriptionStreamPayload) => {
    let baseLabel: string;
    if (stream.streamType === 'bars') {
      baseLabel = 'Bars';
    } else if (stream.streamType === 'ticker') {
      baseLabel = 'Ticker';
    } else {
      baseLabel = 'DOM';
    }
    const requestToken =
      typeof stream.requestId === 'string'
        ? stream.requestId.trim()
        : stream.requestId != null
          ? String(stream.requestId)
          : '';
    if (requestToken) {
      return `${baseLabel}_${requestToken}`;
    }
    return baseLabel;
  }, []);

  const formatSubscriberSubscribedAt = useCallback(
    (subscriber: MarketSubscriptionStreamSubscriberPayload | null) =>
      formatRelativeDuration(subscriber?.subscribedAt ?? null),
    []
  );

  const formatSubscriberPushedAt = useCallback(
    (subscriber: MarketSubscriptionStreamSubscriberPayload | null) =>
      formatRelativeDuration(subscriber?.pushedAt ?? null),
    []
  );

  const renderSubscriberCell = useCallback(
    (subscriber: MarketSubscriptionStreamSubscriberPayload | null) => {
      if (!subscriber) {
        return '—';
      }
      return (
        <div className={styles.subscriberCell}>
          <div className={styles.subscriberOwner}>{formatOwnerId(subscriber.ownerId)}</div>
          {subscriber.name ? (
            <div className={styles.subscriberName}>{subscriber.name}</div>
          ) : null}
        </div>
      );
    },
    []
  );

  const extractStreamSource = useCallback((stream: MarketSubscriptionStreamPayload) => {
    const metadata = stream.metadata;
    if (metadata && typeof metadata === 'object' && !Array.isArray(metadata)) {
      const candidate = (metadata as Record<string, unknown>)['source'];
      if (typeof candidate === 'string' && candidate.trim()) {
        return candidate.trim();
      }
    }
    return '';
  }, []);

  const formatSubscriberSource = useCallback(
    (
      subscriber: MarketSubscriptionStreamSubscriberPayload | null,
      stream: MarketSubscriptionStreamPayload
    ) => {
      const streamSource = extractStreamSource(stream);
      const sourceToken = subscriber?.source ? subscriber.source : streamSource;
      const normalized = sourceToken.trim().toLowerCase();
      if (!normalized) {
        return '行情服务';
      }
      if (normalized === 'account-service') {
        return '账户服务';
      }
      if (normalized === 'market-data-service') {
        return '行情服务';
      }
      return sourceToken;
    },
    [extractStreamSource]
  );

  const formatReferenceCountDisplay = useCallback(
    (
      subscriber: MarketSubscriptionStreamSubscriberPayload | null,
      stream: MarketSubscriptionStreamPayload
    ) => {
      if (subscriber && subscriber.referenceCount != null) {
        return subscriber.referenceCount;
      }
      if (stream.totalReferences != null) {
        return stream.totalReferences;
      }
      if (stream.ownerCount != null) {
        return stream.ownerCount;
      }
      return '—';
    },
    []
  );

  const subscriptionStatusText = subscriptionStatus === 'updating' ? '同步中…' : '已同步';
  const subscriptionUpdatedAtLabel = useMemo(
    () => formatTimestamp(subscriptionUpdatedAt ?? null),
    [subscriptionUpdatedAt]
  );
  const subscriptionTelemetryLabel = useMemo(
    () => describeSubscriptionTelemetry(subscriptionTelemetry),
    [subscriptionTelemetry]
  );
  const subscriptionsSummaryText = useMemo(
    () =>
      `DOM ${streamCounts.dom} · Bars ${streamCounts.bars} · Ticker ${streamCounts.ticker}`,
    [streamCounts.bars, streamCounts.dom, streamCounts.ticker]
  );
  const isSubscriptionsEmpty = subscriptionRows.length === 0;
  const showSubscriptionsLoadingBanner = subscriptionStatus === 'updating';

  const refreshSubscriptions = useCallback(async () => {
    if (!token) {
      dispatch(setMarketDataSubscriptionsStatus({ status: 'idle', error: '当前会话缺少认证信息' }));
      return;
    }
    dispatch(setMarketDataSubscriptionsStatus({ status: 'updating', error: null }));
    try {
      const items = await listActiveSubscriptions(token);
      const updatedAt = new Date().toISOString();
      const merged = mergeSubscriptionLists(memoizedSubscriptions, items);
      dispatch(
        setMarketDataSubscriptions({
          items: merged,
          updatedAt,
          telemetry: { source: 'rest+strategy' },
          error: null
        })
      );
      dispatch(setMarketDataSubscriptionsStatus({ status: 'idle', error: null }));
    } catch (err) {
      const message = err instanceof Error ? err.message : '刷新订阅列表失败';
      dispatch(setMarketDataSubscriptionsStatus({ status: 'idle', error: message }));
    }
  }, [dispatch, token]);

  const handleToggleStreaming = useCallback(() => {
    dispatch(setMarketDataSubscriptionsStreamingEnabled(!streamingEnabled));
  }, [dispatch, streamingEnabled]);

  useEffect(() => {
    if (!open) {
      setConfirmOpen(false);
      clearProgressSubscription();
      setBackfillJob(null);
      setBackfillJobSymbol('');
      setBackfilling(false);
    }
  }, [clearProgressSubscription, open]);

  // 订阅列表改为手动刷新：移除自动刷新

  useEffect(() => {
    if (!confirmOpen) {
      clearProgressSubscription();
      setBackfillJob(null);
      setBackfillJobSymbol('');
    }
  }, [clearProgressSubscription, confirmOpen]);

  const loadCoverage = useCallback(
    async (symbol: string, refresh = false) => {
      if (!token) {
        setError('当前会话缺少认证信息');
        setCoverage(null);
        return;
      }
      setLoading(true);
      try {
        const result = await fetchMarketDataRangesBySymbol(token, { symbol, refresh });
        setCoverage(result);
        setError(null);
      } catch (err) {
        const message = err instanceof Error ? err.message : '获取行情覆盖范围失败';
        setError(message);
        setCoverage(null);
      } finally {
        setLoading(false);
      }
    },
    [token]
  );

  useEffect(() => {
    if (!open || !selectedSymbol || !token) {
      return;
    }
    void loadCoverage(selectedSymbol);
  }, [open, selectedSymbol, token, loadCoverage]);

  const handleRefresh = useCallback(() => {
    if (!selectedSymbol) {
      return;
    }
    void loadCoverage(selectedSymbol, true);
  }, [loadCoverage, selectedSymbol]);

  const handleStopSubscription = useCallback(
    async (
      subscriptionId: string,
      symbol: string,
      streamType: MarketSubscriptionStreamType,
      ownerId?: string | null,
      source?: string | null
    ) => {
      if (!token) {
        dispatch(
          addToast({
            message: '当前会话缺少认证信息',
            variant: 'error'
          })
        );
        return;
      }
      const stopKey = stopKeyFor(subscriptionId, streamType, ownerId);
      try {
        setStoppingKey(stopKey);
        await stopMarketSubscription(token, {
          subscriptionId,
          symbol,
          ownerId: ownerId ?? null,
          source: source ?? undefined,
          streams: [streamType]
        });
        dispatch(
          addToast({
            message: `已停止订阅：${subscriptionId}`,
            variant: 'success'
          })
        );
        // Refresh current subscriptions list to reflect the change
        await refreshSubscriptions();
      } catch (err) {
        const message = err instanceof Error ? err.message : '停止订阅失败';
        dispatch(
          addToast({
            message: `停止订阅失败：${message}`,
            variant: 'error'
          })
        );
      } finally {
        setStoppingKey(null);
      }
    },
    [dispatch, stopKeyFor, token, refreshSubscriptions]
  );

  const handleResubscribe = useCallback(
    async (subscriptionId: string, symbol: string) => {
      if (!token) {
        dispatch(
          addToast({
            message: '当前会话缺少认证信息',
            variant: 'error'
          })
        );
        return;
      }
      const key = `${subscriptionId}:resubscribe`;
      try {
        setResubscribingKey(key);
        const result = await resubscribeMarketSubscriptions(token, {
          subscriptionId,
          symbol
        });
        const ok = Number.isFinite(result?.active) && Number.isFinite(result?.restarted);
        const message = ok
          ? `已重新订阅：重启 ${result.restarted ?? 0} / 活跃 ${result.active ?? 0}`
          : '已触发重新订阅';
        dispatch(
          addToast({
            message,
            variant: 'success'
          })
        );
        await refreshSubscriptions();
      } catch (err) {
        const message = err instanceof Error ? err.message : '重新订阅失败';
        dispatch(
          addToast({
            message: `重新订阅失败：${message}`,
            variant: 'error'
          })
        );
      } finally {
        setResubscribingKey(null);
      }
    },
    [dispatch, token, refreshSubscriptions]
  );

  const handleDirectoryRefresh = useCallback(() => {
    if (!token) {
      setError('当前会话缺少认证信息');
      return;
    }
    const applyDirectoryResult = (result: MarketDirectoryResult) => {
      setSymbols(result.symbols);
      if (result.symbols.length) {
        const firstSymbol = result.symbols[0].symbol;
        setSelectedSymbol((previous) =>
          previous && result.symbols.some((item) => item.symbol === previous) ? previous : firstSymbol
        );
      } else {
        setSelectedSymbol('');
      }
      setError(null);
    };
    setDirectoryLoading(true);
    const refreshDirectory = async () => {
      try {
        const result = await refreshMarketDirectory(token);
        applyDirectoryResult(result);
      } catch (refreshError) {
        try {
          const fallbackResult = await fetchMarketDirectory(token);
          applyDirectoryResult(fallbackResult);
        } catch (fallbackError) {
          const fallbackMessage = fallbackError instanceof Error ? fallbackError.message : null;
          const refreshMessage = refreshError instanceof Error ? refreshError.message : null;
          setError(fallbackMessage ?? refreshMessage ?? '刷新行情目录失败');
        }
      } finally {
        setDirectoryLoading(false);
      }
    };
    void refreshDirectory();
  }, [token]);

  const finalizeBackfill = useCallback(
    (jobId: string, options?: { success?: boolean }) => {
      clearProgressSubscription();
      setBackfilling(false);
      setBackfillJob((previous) => {
        if (!previous || previous.id !== jobId) {
          return previous;
        }
        return { ...previous, executed: true, progress: previous.progress };
      });
      const targetSymbol = backfillJobSymbol || selectedSymbol;
      const shouldRefresh = options?.success !== false;
      if (shouldRefresh && targetSymbol) {
        dispatch(
          addToast({
            message: `补录任务 ${jobId} 已完成（${targetSymbol}）`,
            variant: 'success',
            preventDuplicates: true
          })
        );
      }
      setConfirmOpen(false);
      setBackfillJobSymbol('');
      setBackfillJob(null);
      if (shouldRefresh && targetSymbol) {
        void loadCoverage(targetSymbol, true);
      }
    },
    [backfillJobSymbol, clearProgressSubscription, dispatch, loadCoverage, selectedSymbol]
  );

  const handleConfirmModalClose = useCallback(() => {
    if (backfilling) {
      return;
    }
    setConfirmOpen(false);
  }, [backfilling]);

  const handleBackfillConfirm = useCallback(() => {
    if (!selectedSymbol || !token) {
      return;
    }
    const secType = currentSymbol?.secType ?? null;
    const timeframe = `bar_${selectedInterval}`;
    const normalizedDuration = Number.isFinite(durationYears) ? Math.max(1, Math.round(durationYears)) : 1;
    const payload: Parameters<typeof requestHistoricalBackfill>[1] = {
      symbol: selectedSymbol,
      secType,
      timeframe,
      durationYears: normalizedDuration
    };
    setBackfilling(true);
    setError(null);
    setBackfillJob(null);
    setBackfillJobSymbol(selectedSymbol);
    void requestHistoricalBackfill(token, payload)
      .then((response: HistoricalBackfillJobResponse) => {
        const job = response.job;
        dispatch(
          addToast({
            message: `已提交 ${selectedSymbol} 的补录请求（任务 ${job.id}）`,
            variant: 'success',
            preventDuplicates: true
          })
        );
        setBackfillJob(job);
        if (job.executed) {
          finalizeBackfill(job.id);
        }
      })
      .catch((err: unknown) => {
        const message = err instanceof Error ? err.message : '补录请求失败';
        setError(message);
        setBackfilling(false);
        setBackfillJob(null);
        setBackfillJobSymbol('');
        dispatch(
          addToast({
            message: `补录失败：${message}`,
            variant: 'error'
          })
        );
      });
  }, [
    currentSymbol,
    dispatch,
    durationYears,
    finalizeBackfill,
    selectedInterval,
    selectedSymbol,
    token
  ]);

  const handleBackfillOpen = useCallback(() => {
    if (!selectedSymbol || !token) {
      return;
    }
    setBackfillJob(null);
    setBackfillJobSymbol('');
    setError(null);
    setConfirmOpen(true);
  }, [selectedSymbol, token]);

  useEffect(() => {
    const jobId = backfillJob?.id ?? null;
    if (!confirmOpen || !token || !jobId || backfillJob?.executed) {
      return;
    }
    clearProgressSubscription();
    const subscription = subscribeMarketBackfillProgress({
      jobId,
      tokenProvider: () => token,
      onProgress: (event: MarketBackfillProgressEvent) => {
        setBackfillJob((previous) => {
          if (!previous || previous.id !== event.jobId) {
            return previous;
          }
          return {
            id: event.jobId,
            executed: event.executed,
            progress: event.progress
          };
        });
        if (event.executed) {
          finalizeBackfill(event.jobId);
        }
      },
      onError: (error) => {
        const message = error instanceof Error ? error.message : '补录进度订阅失败';
        setError(message);
        dispatch(
          addToast({
            message: `补录进度订阅失败：${message}`,
            variant: 'error'
          })
        );
        finalizeBackfill(jobId, { success: false });
      }
    });
    progressSubscriptionRef.current = subscription;
    return () => {
      subscription.dispose();
      if (progressSubscriptionRef.current === subscription) {
        progressSubscriptionRef.current = null;
      }
    };
  }, [
    backfillJob?.executed,
    backfillJob?.id,
    clearProgressSubscription,
    confirmOpen,
    dispatch,
    finalizeBackfill,
    token
  ]);

  const renderStatsCard = (
    title: string,
    stats: MarketDataCoverageStats | null,
    keyName: 'bars' | 'dom'
  ) => (
    <div className={styles.statCard} data-testid={`market-data-stat-${keyName}`}>
      <div className={styles.statHeader}>
        <div className={styles.statTitle}>{title}</div>
        <div className={styles.statSubtitle}>{describeDataTypes(stats)}</div>
      </div>
      <div className={styles.statBody}>
        <div className={styles.statRow}>
          <span className={styles.statLabel}>覆盖区间</span>
          <span className={styles.statValue}>
            {formatTimestamp(stats?.start)} ~ {formatTimestamp(stats?.end)}
          </span>
        </div>
        <div className={styles.statRow}>
          <span className={styles.statLabel}>文件总数</span>
          <span
            className={styles.statValue}
            data-testid={`market-data-stat-${keyName}-file-count`}
          >
            {formatNumber(stats?.fileCount)}
          </span>
        </div>
        <div className={styles.statRow}>
          <span className={styles.statLabel}>累计体积</span>
          <span
            className={styles.statValue}
            data-testid={`market-data-stat-${keyName}-total-size`}
          >
            {formatBytes(stats?.totalSize)}
          </span>
        </div>
        <div className={styles.statRow}>
          <span className={styles.statLabel}>记录条数</span>
          <span
            className={styles.statValue}
            data-testid={`market-data-stat-${keyName}-record-count`}
          >
            {formatNumber(stats?.recordCount ?? null)}
          </span>
        </div>
        <div className={styles.statRow}>
          <span className={styles.statLabel}>成交量</span>
          <span
            className={styles.statValue}
            data-testid={`market-data-stat-${keyName}-total-volume`}
          >
            {formatNumber(stats?.totalVolume ?? null)}
          </span>
        </div>
      </div>
    </div>
  );

  return (
    <Modal
      open={open}
      onClose={onClose}
      title="行情数据"
      subtitle="查看存档覆盖或管理实时订阅"
      size="lg"
    >
      <div className={styles.container}>
        <div className={styles.tabs}>
          <button
            type="button"
            className={activeTab === 'coverage' ? styles.tabButtonActive : styles.tabButton}
            onClick={() => setActiveTab('coverage')}
          >
            覆盖统计
          </button>
          <button
            type="button"
            className={activeTab === 'subscriptions' ? styles.tabButtonActive : styles.tabButton}
            onClick={() => setActiveTab('subscriptions')}
          >
            实时订阅
          </button>
        </div>
        {activeTab === 'coverage' ? (
          <div className={styles.controls}>
            <div className={styles.field}>
              <label className={styles.label} htmlFor="market-data-symbol">
                选择符号
              </label>
              <select
                id="market-data-symbol"
                className={styles.select}
                value={selectedSymbol}
                onChange={(event) => setSelectedSymbol(event.target.value)}
                disabled={symbols.length === 0 || loading}
              >
                {symbols.map((item) => (
                  <option key={item.symbol} value={item.symbol}>
                    {item.symbol}
                  </option>
                ))}
              </select>
            </div>
            <div className={styles.buttonGroup}>
              <button
                type="button"
                className={styles.secondaryButton}
                onClick={handleDirectoryRefresh}
                disabled={directoryLoading || !token}
              >
                {directoryLoading ? '刷新中…' : '刷新目录'}
              </button>
              <button
                type="button"
                className={styles.secondaryButton}
                onClick={handleRefresh}
                disabled={loading || !selectedSymbol}
              >
                {loading ? '加载中…' : '刷新范围'}
              </button>
            </div>
          </div>
        ) : (
          <div className={clsx(styles.controls, styles.subsControls)}>
            <div className={styles.subsMeta} data-testid="market-data-subs-meta">
              <div className={styles.subsMetaRow}>
                <span className={styles.subsMetaLabel}>同步状态</span>
                <span className={styles.subsMetaValue} data-testid="market-data-subs-status">
                  <span
                    className={clsx(styles.subsStatusDot, {
                      [styles.subsStatusDotActive]: subscriptionStatus === 'updating'
                    })}
                  />
                  {subscriptionStatusText}
                </span>
              </div>
              <div className={styles.subsMetaRow}>
                <span className={styles.subsMetaLabel}>最近更新</span>
                <span className={styles.subsMetaValue} data-testid="market-data-subs-updated-at">
                  {subscriptionUpdatedAtLabel}
                </span>
              </div>
              <div className={styles.subsMetaRow}>
                <span className={styles.subsMetaLabel}>来源</span>
                <span className={styles.subsMetaValue} data-testid="market-data-subs-source">
                  {subscriptionTelemetryLabel}
                </span>
              </div>
              <div className={styles.subsMetaRow}>
                <span className={styles.subsMetaLabel}>订阅统计</span>
                <span className={styles.subsMetaValue} data-testid="market-data-subs-summary">
                  {subscriptionsSummaryText}
                </span>
              </div>
            </div>
            <div className={styles.buttonGroup}>
              <button
                type="button"
                className={clsx(
                  styles.streamingToggle,
                  streamingEnabled && styles.streamingToggleActive
                )}
                onClick={handleToggleStreaming}
                aria-pressed={streamingEnabled}
                data-testid="market-data-streaming-toggle"
              >
                <span
                  className={clsx(
                    styles.streamingToggleIndicator,
                    streamingEnabled
                      ? styles.streamingToggleIndicatorOn
                      : styles.streamingToggleIndicatorOff
                  )}
                />
                {streamingEnabled ? 'Streaming 模式' : '手动模式'}
              </button>
              <button
                type="button"
                className={styles.secondaryButton}
                onClick={() => void refreshSubscriptions()}
                disabled={subscriptionStatus === 'updating' || !token}
              >
                {subscriptionStatus === 'updating' ? '同步中…' : '刷新订阅'}
              </button>
            </div>
            <div className={styles.streamingHint}>
              {streamingEnabled
                ? '已开启实时推送，订阅列表会自动更新。'
                : '已切换到手动模式，仅在点击“刷新订阅”时更新列表。'}
            </div>
          </div>
        )}
        {activeTab === 'coverage' ? (
          <>
            {error ? <div className={styles.errorBanner}>{error}</div> : null}
            <div className={styles.refreshRow}>
              <span className={styles.refreshLabel}>目录刷新时间</span>
              <span className={styles.refreshValue}>{lastRefreshedText}</span>
            </div>
            <div className={styles.statsGrid}>
              {renderStatsCard('K 线数据', coverage?.bars ?? null, 'bars')}
              {renderStatsCard('DOM 数据', coverage?.dom ?? null, 'dom')}
            </div>
            <div className={styles.footer}>
              <div className={styles.windowHint}>{recommendedWindowHint}</div>
              <button
                type="button"
                className={styles.primaryButton}
                onClick={handleBackfillOpen}
                disabled={backfilling || !selectedSymbol || !token}
              >
                {backfilling ? '补录中…' : '补录'}
              </button>
            </div>
          </>
        ) : (
          <>
            {subscriptionError ? (
              <div className={styles.errorBanner} data-testid="market-data-subs-error">
                {subscriptionError}
              </div>
            ) : null}
            {!streamingEnabled ? (
              <div className={styles.manualModeBanner} data-testid="market-data-subs-manual-banner">
                WebSocket 推送已暂停，当前表格保留最近一次刷新结果。
              </div>
            ) : null}
            {showSubscriptionsLoadingBanner ? (
              <div className={styles.subsLoading} data-testid="market-data-subs-loading">
                <span className={styles.subsLoadingSpinner} />
                同步中…
              </div>
            ) : null}
            {!subscriptionError && !showSubscriptionsLoadingBanner && isSubscriptionsEmpty ? (
              <div className={styles.subsEmpty} data-testid="market-data-subs-empty">
                当前没有实时订阅
              </div>
            ) : null}
            {!subscriptionError && !isSubscriptionsEmpty ? (
              <>
                <div className={styles.subsHeader}>
                  <div>Symbol</div>
                  <div>流类型</div>
                  <div>订阅者</div>
                  <div>来源</div>
                  <div>订阅时间</div>
                  <div>push时间</div>
                  <div>引用数</div>
                  <div className={styles.subsActions}>操作</div>
                </div>
                {subscriptionRows.map((row) => {
                  const stopKey = stopKeyFor(
                    row.stream.subscriptionId,
                    row.stream.streamType,
                    row.subscriber?.ownerId ?? null
                  );
                  return (
                    <div
                      className={styles.subsRow}
                      data-testid="market-data-subs-row"
                      key={row.key}
                    >
                      <div>{row.symbol}</div>
                      <div>{formatStreamLabel(row.stream)}</div>
                      <div>{renderSubscriberCell(row.subscriber)}</div>
                      <div>{formatSubscriberSource(row.subscriber, row.stream)}</div>
                      <div>{formatSubscriberSubscribedAt(row.subscriber)}</div>
                      <div>{formatSubscriberPushedAt(row.subscriber)}</div>
                      <div>{formatReferenceCountDisplay(row.subscriber, row.stream)}</div>
                      <div className={styles.subsActions}>
                        <button
                          type="button"
                          className={styles.secondaryButton}
                          onClick={() =>
                            handleResubscribe(
                              row.stream.subscriptionId,
                              row.symbol
                            )
                          }
                          disabled={!token || resubscribingKey === `${row.stream.subscriptionId}:resubscribe`}
                        >
                          {resubscribingKey === `${row.stream.subscriptionId}:resubscribe` ? '处理中…' : '重新订阅'}
                        </button>
                        <button
                          type="button"
                          className={styles.secondaryButton}
                          onClick={() =>
                            handleStopSubscription(
                              row.stream.subscriptionId,
                              row.symbol,
                              row.stream.streamType,
                              row.subscriber?.ownerId ?? null,
                              row.subscriber?.source ?? extractStreamSource(row.stream)
                            )
                          }
                          disabled={!row.subscriber || stoppingKey === stopKey}
                        >
                          {stoppingKey === stopKey ? '处理中…' : '取消订阅'}
                        </button>
                      </div>
                    </div>
                  );
                })}
              </>
            ) : null}
          </>
        )}
      </div>
      <Modal
        open={confirmOpen}
        onClose={handleConfirmModalClose}
        title="确认补录请求"
        size="md"
      >
        <div className={styles.confirmContent}>
          <div className={styles.confirmMessage}>
            确认为 <span className={styles.confirmSymbol}>{selectedSymbol}</span> 发起历史补录请求？
          </div>
          <div className={styles.confirmDetails}>
            <div className={styles.confirmDetailRow}>
              <span className={styles.confirmDetailLabel}>Symbol</span>
              <span className={styles.confirmDetailValue}>{selectedSymbol || '—'}</span>
            </div>
            <div className={styles.confirmDetailRow}>
              <span className={styles.confirmDetailLabel}>Interval</span>
              <div className={styles.confirmDetailControl}>
                <select
                  className={styles.confirmSelect}
                  value={selectedInterval}
                  onChange={(event) => setSelectedInterval(event.target.value as '1s' | '1m' | '5m')}
                  disabled={backfilling}
                >
                  <option value="1s">1s</option>
                  <option value="1m">1m</option>
                  <option value="5m">5m</option>
                </select>
              </div>
            </div>
            <div className={styles.confirmDetailRow}>
              <span className={styles.confirmDetailLabel}>Duration</span>
              <div className={styles.confirmDetailControl}>
                <input
                  type="number"
                  min={1}
                  className={styles.confirmInput}
                  value={durationYears}
                  onChange={(event) => {
                    const next = Number.parseInt(event.target.value, 10);
                    setDurationYears(Number.isNaN(next) ? 1 : Math.max(1, next));
                  }}
                  disabled={backfilling}
                />
                <span className={styles.confirmDetailUnit}>年</span>
              </div>
            </div>
            <div className={styles.confirmDetailHint}>{derivedTimeframeDescription}</div>
          </div>
          {backfillJob ? (
            <div className={styles.progressSection} data-testid="backfill-progress">
              <div className={styles.progressBar}>
                <div
                  className={styles.progressIndicator}
                  style={{ width: `${progressPercent ?? 0}%` }}
                />
              </div>
              <div className={styles.progressStatusRow}>
                <span className={styles.progressPercent}>
                  {progressPercent != null ? `${Math.round(progressPercent)}%` : '等待进度…'}
                </span>
                <span className={styles.progressStatusText}>{progressStatusText}</span>
              </div>
              {progressMessage ? <div className={styles.progressMessage}>{progressMessage}</div> : null}
            </div>
          ) : null}
          <div className={styles.confirmActions}>
            <button
              type="button"
              className={styles.confirmCancelButton}
              onClick={handleConfirmModalClose}
              disabled={backfilling}
            >
              取消
            </button>
            <button
              type="button"
              className={styles.confirmSubmitButton}
              onClick={handleBackfillConfirm}
              disabled={backfilling}
            >
              {confirmButtonLabel}
            </button>
          </div>
        </div>
      </Modal>
    </Modal>
  );
}

export default MarketDataModal;

export const __TESTING__ = {
  resolveBackfillWindow,
  formatBackfillWindow,
  toTimeframe
};
