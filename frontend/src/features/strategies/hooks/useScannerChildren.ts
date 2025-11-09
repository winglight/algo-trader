import { useCallback, useEffect, useMemo } from 'react';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import {
  loadScannerChildren,
  loadScannerSelections,
  submitScannerOverrides
} from '@store/thunks/strategies';
import type {
  ScannerChildRuntime,
  ScannerRuntimeState,
  ScannerSelectionLite
} from '@features/dashboard/types';
import type {
  ScannerChildViewModel,
  ScannerRuntimeViewModel,
  ScannerSelectionViewModel
} from '../../../types/strategies';

interface UseScannerChildrenOptions {
  pollIntervalMs?: number;
  strategyName?: string | null;
}

interface UseScannerChildrenResult {
  loading: boolean;
  refreshing: boolean;
  submitting: boolean;
  error: string | null;
  runtime: ScannerRuntimeViewModel | null;
  children: ScannerChildViewModel[];
  selections: ScannerSelectionViewModel[];
  overrides: string[];
  refresh: () => Promise<void>;
  submitOverrides: (symbols: string[]) => Promise<void>;
}

const DEFAULT_POLL_INTERVAL = 15000;

const toNumber = (value: unknown): number | null => {
  if (typeof value === 'number' && Number.isFinite(value)) {
    return value;
  }
  if (typeof value === 'string') {
    const trimmed = value.trim();
    if (!trimmed) {
      return null;
    }
    const parsed = Number(trimmed);
    return Number.isFinite(parsed) ? parsed : null;
  }
  if (typeof value === 'boolean') {
    return value ? 1 : 0;
  }
  return null;
};

const toStringOrNull = (value: unknown): string | null => {
  if (typeof value === 'string') {
    const trimmed = value.trim();
    return trimmed || null;
  }
  if (value == null) {
    return null;
  }
  if (typeof value === 'number' && Number.isFinite(value)) {
    return String(value);
  }
  return null;
};

const pickFirstNumber = (...values: Array<unknown>): number | null => {
  for (const value of values) {
    const parsed = toNumber(value);
    if (parsed != null) {
      return parsed;
    }
  }
  return null;
};

const pickFirstString = (...values: Array<unknown>): string | null => {
  for (const value of values) {
    const parsed = toStringOrNull(value);
    if (parsed) {
      return parsed;
    }
  }
  return null;
};

const toRecordOrNull = (value: unknown): Record<string, unknown> | null => {
  if (!value || typeof value !== 'object') {
    return null;
  }
  return value as Record<string, unknown>;
};

const toStringList = (value: unknown): string[] => {
  if (!value) {
    return [];
  }
  const buildFromArray = (items: unknown[]): string[] => {
    return items
      .map((item) => {
        if (typeof item === 'string') {
          return item.trim();
        }
        if (typeof item === 'number' && Number.isFinite(item)) {
          return String(item);
        }
        if (item && typeof item === 'object' && 'symbol' in (item as Record<string, unknown>)) {
          const symbolCandidate = toStringOrNull((item as Record<string, unknown>).symbol);
          return symbolCandidate ?? '';
        }
        return '';
      })
      .map((entry) => entry.toUpperCase())
      .filter((entry) => Boolean(entry));
  };

  if (Array.isArray(value)) {
    return Array.from(new Set(buildFromArray(value)));
  }

  if (typeof value === 'string') {
    const tokens = value
      .split(/[\n,\s]+/)
      .map((token) => token.trim())
      .filter((token) => Boolean(token));
    return Array.from(new Set(tokens.map((token) => token.toUpperCase())));
  }

  return [];
};

const extractOverrideSymbols = (
  runtime: ScannerRuntimeState | null | undefined
): string[] => {
  if (!runtime) {
    return [];
  }
  const direct = toStringList((runtime as { overrides?: unknown }).overrides);
  if (direct.length) {
    return direct;
  }
  const metadata = toRecordOrNull(runtime.metadata);
  if (!metadata) {
    return [];
  }
  const candidateKeys = [
    'overrides',
    'override_symbols',
    'overrideSymbols',
    'manual_overrides',
    'symbols',
    'children'
  ];
  for (const key of candidateKeys) {
    if (Object.prototype.hasOwnProperty.call(metadata, key)) {
      const list = toStringList(metadata[key]);
      if (list.length) {
        return list;
      }
    }
  }
  return [];
};

const deriveChildStatus = (
  status: unknown,
  metadata: Record<string, unknown> | null
): string | null => {
  if (typeof status === 'string') {
    return status;
  }
  if (status && typeof status === 'object') {
    const record = status as Record<string, unknown>;
    if (typeof record.status === 'string') {
      return record.status;
    }
    if (typeof record.state === 'string') {
      return record.state;
    }
    if (typeof record.active === 'boolean') {
      return record.active ? 'running' : 'stopped';
    }
    if (typeof record.enabled === 'boolean') {
      return record.enabled ? 'enabled' : 'disabled';
    }
  }
  if (metadata) {
    const candidate = metadata.status ?? metadata.state;
    if (typeof candidate === 'string') {
      return candidate;
    }
  }
  return null;
};

const mapChildViewModel = (child: ScannerChildRuntime): ScannerChildViewModel => {
const resolveIntervalMetrics = (
  metrics: Record<string, unknown> | null,
  interval: string | null | undefined
): Record<string, unknown> | null => {
  if (!metrics || !interval) {
    return metrics;
  }
  const intervalsCandidate =
    toRecordOrNull((metrics as Record<string, unknown>).intervals) ??
    toRecordOrNull((metrics as Record<string, unknown>).by_interval) ??
    toRecordOrNull((metrics as Record<string, unknown>).interval_metrics);
  if (!intervalsCandidate) {
    return metrics;
  }
  const normalizedKey = interval.toLowerCase();
  const direct = intervalsCandidate[interval] ?? intervalsCandidate[normalizedKey];
  if (toRecordOrNull(direct)) {
    return {
      ...metrics,
      ...(direct as Record<string, unknown>)
    };
  }
  return metrics;
};

const mapChildViewModel = (
  child: ScannerChildRuntime,
  options: { interval?: string | null } = {}
): ScannerChildViewModel => {
  const metadata = toRecordOrNull((child as { metadata?: unknown }).metadata);
  const baseMetrics = toRecordOrNull(child.metrics) ?? metadata ?? null;
  const metrics = resolveIntervalMetrics(baseMetrics, options.interval);
  const status = deriveChildStatus(child.status, metadata);
  const name = pickFirstString(child.name, child.symbol, child.id) ?? child.id;
  const pnl = pickFirstNumber(child.pnl, child.realized_pnl, child.unrealized_pnl, metrics?.pnl);
  const realizedPnl = pickFirstNumber(child.realized_pnl, metrics?.realized_pnl);
  const unrealizedPnl = pickFirstNumber(child.unrealized_pnl, metrics?.unrealized_pnl);
  const trades = pickFirstNumber(
    child.trade_count,
    metrics?.trades,
    metrics?.trade_count,
    metrics?.total_trades
  );
  const runtimeSeconds = pickFirstNumber(child.runtime_seconds, metrics?.runtime_seconds);
  const originFile = pickFirstString(child.origin_file, metrics?.origin_file);
  const originModule = pickFirstString(child.origin_module, metrics?.origin_module);
  const originPath = pickFirstString(child.origin_path, metrics?.origin_path, originFile);
  const parentStrategyId = pickFirstString(
    child.parent_strategy_id,
    (metrics as Record<string, unknown> | null)?.parent_strategy_id
  );

  return {
    id: child.id,
    name,
    symbol: pickFirstString(child.symbol, metrics?.symbol),
    status: status ?? pickFirstString(metrics?.status),
    pnl,
    realizedPnl,
    unrealizedPnl,
    trades,
    runtimeSeconds,
    originFile: originFile ?? null,
    originModule: originModule ?? null,
    originPath: originPath ?? null,
    parentStrategyId: parentStrategyId ?? null,
    metrics,
    startedAt: pickFirstString(child.created_at, metrics?.created_at) ?? null,
    updatedAt: pickFirstString(child.updated_at, metrics?.updated_at) ?? null
  };
};

const mapSelectionViewModel = (
  selection: ScannerSelectionLite,
  index: number
): ScannerSelectionViewModel => {
  const details = toRecordOrNull(selection.details);
  const rank = pickFirstNumber(selection.rank, details?.rank) ?? index + 1;
  const score = pickFirstNumber(selection.score, details?.score);
  const price = pickFirstNumber(selection.price, details?.price, details?.last_price);
  const change = pickFirstNumber(selection.change, details?.change, details?.price_change);
  const changePercent = pickFirstNumber(
    selection.change_percent,
    details?.change_percent,
    details?.changePercent,
    details?.percent_change
  );
  const volume = pickFirstNumber(selection.volume, details?.volume, details?.avg_volume);
  const contractId: string | number | null = (() => {
    if (typeof selection.contract_id === 'string' || typeof selection.contract_id === 'number') {
      return selection.contract_id;
    }
    if (typeof details?.contract_id === 'string' || typeof details?.contract_id === 'number') {
      return details.contract_id as string | number;
    }
    if (typeof details?.contractId === 'string' || typeof details?.contractId === 'number') {
      return details.contractId as string | number;
    }
    return null;
  })();

  return {
    symbol: selection.symbol,
    rank,
    score,
    price,
    change,
    changePercent,
    volume,
    contractId: contractId ?? null,
    details
  };
};

const resolveRuntimeStatus = (
  status: unknown,
  metadata: Record<string, unknown> | null
): string | null => {
  if (typeof status === 'string') {
    return status;
  }
  if (status && typeof status === 'object') {
    const record = status as Record<string, unknown>;
    if (typeof record.status === 'string') {
      return record.status;
    }
    if (typeof record.state === 'string') {
      return record.state;
    }
    if (typeof record.active === 'boolean') {
      return record.active ? 'running' : 'stopped';
    }
    if (typeof record.enabled === 'boolean') {
      return record.enabled ? 'enabled' : 'disabled';
    }
  }
  if (metadata) {
    const candidate = metadata.status ?? metadata.state;
    if (typeof candidate === 'string') {
      return candidate;
    }
  }
  return null;
};

const mapRuntimeViewModel = (
  runtime: ScannerRuntimeState | null,
  options: {
    strategyId: string | null;
    strategyName: string | null;
    refreshedAt: string | null;
    overrides: string[];
  }
): ScannerRuntimeViewModel | null => {
  if (!runtime) {
    return null;
  }
  const metadata = toRecordOrNull(runtime.metadata);
  const scheduleInterval = pickFirstString(
    (runtime as { schedule_interval?: unknown }).schedule_interval,
    metadata?.interval,
    metadata?.schedule_interval
  );
  const scheduleTimezone = pickFirstString(
    (runtime as { schedule_timezone?: unknown }).schedule_timezone,
    metadata?.timezone,
    metadata?.schedule_timezone
  );

  return {
    strategyId: options.strategyId,
    strategyName: options.strategyName,
    status: resolveRuntimeStatus(runtime.status, metadata),
    triggerReason: pickFirstString(runtime.trigger_reason, metadata?.trigger_reason),
    lastRun: pickFirstString(runtime.last_run, metadata?.last_run),
    lastError: pickFirstString(runtime.last_error, metadata?.last_error),
    lastUpdated: pickFirstString(runtime.last_updated, options.refreshedAt),
    lastStopped: pickFirstString(runtime.last_stopped, metadata?.last_stopped),
    maxChildren: pickFirstNumber(runtime.max_children, metadata?.max_children),
    selectionLimit: pickFirstNumber(runtime.selection_limit, metadata?.selection_limit),
    childStrategyType: pickFirstString(runtime.child_strategy_type, metadata?.child_strategy_type),
    totalCandidates: pickFirstNumber(runtime.total_candidates, metadata?.total_candidates),
    scheduleInterval: scheduleInterval ?? null,
    scheduleTimezone: scheduleTimezone ?? null,
    refreshedAt: options.refreshedAt ?? null,
    metadata,
    overrides: options.overrides
  };
};

export function useScannerChildren(
  strategyId: string | null | undefined,
  options: UseScannerChildrenOptions = {}
): UseScannerChildrenResult {
  const dispatch = useAppDispatch();
  const { pollIntervalMs = DEFAULT_POLL_INTERVAL, strategyName = null } = options;

  const childrenEntry = useAppSelector((state) =>
    strategyId ? state.strategies.scannerChildren[strategyId] : undefined
  );
  const selectionsEntry = useAppSelector((state) =>
    strategyId ? state.strategies.scannerSelections[strategyId] : undefined
  );
  const fallbackMode = useAppSelector((state) => state.strategies.fallbackMode);

  const runtimeState = selectionsEntry?.runtime ?? null;
  const overrides = selectionsEntry?.overrides ?? extractOverrideSymbols(runtimeState);

  const runtime = useMemo(() => {
    return mapRuntimeViewModel(runtimeState, {
      strategyId: strategyId ?? null,
      strategyName: strategyName ?? null,
      refreshedAt: selectionsEntry?.refreshedAt ?? null,
      overrides
    });
  }, [runtimeState, strategyId, strategyName, selectionsEntry?.refreshedAt, overrides]);

  const children = useMemo<ScannerChildViewModel[]>(() => {
    const items = childrenEntry?.items ?? [];
    const interval = runtime?.scheduleInterval ?? null;
    const mapped = items.map((child) => mapChildViewModel(child, { interval }));
    mapped.sort((a, b) => {
      if (a.updatedAt && b.updatedAt) {
        return a.updatedAt > b.updatedAt ? -1 : a.updatedAt < b.updatedAt ? 1 : 0;
      }
      if (a.updatedAt) {
        return -1;
      }
      if (b.updatedAt) {
        return 1;
      }
      return a.name.localeCompare(b.name);
    });
    return mapped;
  }, [childrenEntry?.items, runtime?.scheduleInterval]);

  const selections = useMemo<ScannerSelectionViewModel[]>(() => {
    const items = selectionsEntry?.selections ?? [];
    return items.map((entry, index) => mapSelectionViewModel(entry, index));
  }, [selectionsEntry?.selections]);

  const childrenStatus = childrenEntry?.status ?? 'idle';
  const selectionsStatus = selectionsEntry?.status ?? 'idle';
  const loading = Boolean(
    (childrenStatus === 'loading' && !childrenEntry?.initialized) ||
      (selectionsStatus === 'loading' && !selectionsEntry?.initialized)
  );
  const refreshing = Boolean(
    (childrenStatus === 'loading' && childrenEntry?.initialized) ||
      (selectionsStatus === 'loading' && selectionsEntry?.initialized)
  );
  const submitting = (selectionsEntry?.submitStatus ?? 'idle') === 'loading';
  const error =
    selectionsEntry?.submitError ?? selectionsEntry?.error ?? childrenEntry?.error ?? null;

  const refresh = useCallback(async () => {
    if (!strategyId) {
      throw new Error('缺少策略身份信息，无法刷新子策略信息');
    }
    await Promise.all([
      dispatch(loadScannerChildren({ strategyId })).unwrap(),
      dispatch(loadScannerSelections({ strategyId })).unwrap()
    ]);
  }, [dispatch, strategyId]);

  const submitOverrides = useCallback(
    async (symbols: string[]) => {
      if (!strategyId) {
        throw new Error('缺少策略身份信息，无法提交覆盖列表');
      }
      await dispatch(submitScannerOverrides({ strategyId, symbols })).unwrap();
      await dispatch(loadScannerSelections({ strategyId })).unwrap();
    },
    [dispatch, strategyId]
  );

  useEffect(() => {
    if (!strategyId) {
      return;
    }
    dispatch(loadScannerChildren({ strategyId }));
    dispatch(loadScannerSelections({ strategyId }));
  }, [dispatch, strategyId]);

  useEffect(() => {
    if (!strategyId || fallbackMode !== 'http-polling') {
      return undefined;
    }
    const refresh = () => {
      dispatch(loadScannerChildren({ strategyId }));
      dispatch(loadScannerSelections({ strategyId }));
    };
    refresh();
    const interval = window.setInterval(refresh, Math.max(5000, pollIntervalMs));
    return () => {
      window.clearInterval(interval);
    };
  }, [dispatch, strategyId, pollIntervalMs, fallbackMode]);

  return useMemo<UseScannerChildrenResult>(
    () => ({
      loading,
      refreshing,
      submitting,
      error,
      runtime,
      children,
      selections,
      overrides,
      refresh,
      submitOverrides
    }),
    [
      loading,
      refreshing,
      submitting,
      error,
      runtime,
      children,
      selections,
      overrides,
      refresh,
      submitOverrides
    ]
  );
}

export default useScannerChildren;
