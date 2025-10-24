import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useAppSelector } from '@store/hooks';
import { getStrategyRuntimeSnapshot } from '@services/strategyApi';
import { resolveRequestUrl } from '@services/config';
import type {
  ScannerChildRuntime,
  ScannerRuntimeSnapshot,
  ScannerSelectionLite,
  StrategyRuntimeDetail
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
      .split(/[,\n\s]+/)
      .map((token) => token.trim())
      .filter((token) => Boolean(token));
    return Array.from(new Set(tokens.map((token) => token.toUpperCase())));
  }

  return [];
};

const extractOverrideSymbols = (runtime: ScannerRuntimeSnapshot | null | undefined): string[] => {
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

const mapChildViewModel = (child: ScannerChildRuntime): ScannerChildViewModel => {
  const metrics = toRecordOrNull(child.metrics);
  const name = pickFirstString(child.name, child.symbol, child.id) ?? child.id;
  const pnl = pickFirstNumber(child.pnl, child.realized_pnl, child.unrealized_pnl);
  const realizedPnl = pickFirstNumber(child.realized_pnl, metrics?.realized_pnl);
  const unrealizedPnl = pickFirstNumber(child.unrealized_pnl, metrics?.unrealized_pnl);
  const trades = pickFirstNumber(child.trade_count, metrics?.trades, metrics?.trade_count, metrics?.total_trades);
  const runtimeSeconds = pickFirstNumber(child.runtime_seconds, metrics?.runtime_seconds);
  const originFile = pickFirstString(child.origin_file, metrics?.origin_file);
  const originModule = pickFirstString(child.origin_module, metrics?.origin_module);
  const originPath = pickFirstString(child.origin_path, metrics?.origin_path, originFile);
  const parentStrategyId = pickFirstString(child.parent_strategy_id, metrics?.parent_strategy_id);

  return {
    id: child.id,
    name,
    symbol: pickFirstString(child.symbol, metrics?.symbol),
    status: pickFirstString(child.status, metrics?.status),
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
      return details.contract_id;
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

const mapRuntimeSnapshot = (
  detail: StrategyRuntimeDetail | null,
  strategyName: string | null
): {
  runtime: ScannerRuntimeViewModel | null;
  children: ScannerChildViewModel[];
  selections: ScannerSelectionViewModel[];
  overrides: string[];
} => {
  const scanner = detail?.snapshot?.scanner ?? null;
  const overrides = extractOverrideSymbols(scanner);

  if (!scanner) {
    return { runtime: null, children: [], selections: [], overrides };
  }

  const activeChildren = Array.isArray(scanner.active_children) ? scanner.active_children : [];
  const selections = Array.isArray(scanner.selections) ? scanner.selections : [];
  const metadata = toRecordOrNull(scanner.metadata);
  const scheduleInterval = pickFirstString(
    (scanner as { schedule_interval?: unknown }).schedule_interval,
    metadata?.interval,
    metadata?.schedule_interval
  );
  const scheduleTimezone = pickFirstString(
    (scanner as { schedule_timezone?: unknown }).schedule_timezone,
    metadata?.timezone,
    metadata?.schedule_timezone
  );

  const runtime: ScannerRuntimeViewModel = {
    strategyId: detail?.strategyId ?? null,
    strategyName,
    status: pickFirstString(scanner.status, metadata?.status),
    triggerReason: pickFirstString(scanner.trigger_reason, metadata?.trigger_reason),
    lastRun: pickFirstString(scanner.last_run, metadata?.last_run),
    lastError: pickFirstString(scanner.last_error, metadata?.last_error),
    lastUpdated: pickFirstString(scanner.last_updated, detail?.snapshot?.refreshedAt),
    lastStopped: pickFirstString(scanner.last_stopped, metadata?.last_stopped),
    maxChildren: pickFirstNumber(scanner.max_children, metadata?.max_children),
    selectionLimit: pickFirstNumber(scanner.selection_limit, metadata?.selection_limit),
    childStrategyType: pickFirstString(scanner.child_strategy_type, metadata?.child_strategy_type),
    totalCandidates: pickFirstNumber(scanner.total_candidates, metadata?.total_candidates),
    scheduleInterval: scheduleInterval ?? null,
    scheduleTimezone: scheduleTimezone ?? null,
    refreshedAt: detail?.snapshot?.refreshedAt ?? null,
    metadata,
    overrides
  };

  const mappedChildren = activeChildren.map(mapChildViewModel);
  mappedChildren.sort((a, b) => {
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

  const mappedSelections = selections.map((entry, index) => mapSelectionViewModel(entry, index));

  return { runtime, children: mappedChildren, selections: mappedSelections, overrides };
};

const normaliseSymbols = (symbols: string[]): string[] => {
  return Array.from(
    new Set(
      symbols
        .map((symbol) => symbol.trim())
        .filter((symbol) => Boolean(symbol))
        .map((symbol) => symbol.toUpperCase())
    )
  );
};

export function useScannerChildren(
  strategyId: string | null | undefined,
  options: UseScannerChildrenOptions = {}
): UseScannerChildrenResult {
  const token = useAppSelector((state) => state.auth?.token ?? null);
  const { pollIntervalMs = DEFAULT_POLL_INTERVAL, strategyName = null } = options;

  const [loading, setLoading] = useState<boolean>(false);
  const [refreshing, setRefreshing] = useState<boolean>(false);
  const [submitting, setSubmitting] = useState<boolean>(false);
  const [error, setError] = useState<string | null>(null);
  const [runtime, setRuntime] = useState<ScannerRuntimeViewModel | null>(null);
  const [children, setChildren] = useState<ScannerChildViewModel[]>([]);
  const [selections, setSelections] = useState<ScannerSelectionViewModel[]>([]);
  const [overrides, setOverrides] = useState<string[]>([]);

  const hasLoadedRef = useRef<boolean>(false);
  const mountedRef = useRef<boolean>(true);
  const loadControllerRef = useRef<AbortController | null>(null);
  const submitControllerRef = useRef<AbortController | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      loadControllerRef.current?.abort();
      submitControllerRef.current?.abort();
    };
  }, []);

  const resetState = useCallback(() => {
    if (!mountedRef.current) {
      return;
    }
    hasLoadedRef.current = false;
    setRuntime(null);
    setChildren([]);
    setSelections([]);
    setOverrides([]);
    setError(null);
    setLoading(false);
    setRefreshing(false);
  }, []);

  const loadData = useCallback(
    async (params: { refresh?: boolean; silent?: boolean } = {}) => {
      if (!strategyId || !token) {
        resetState();
        return;
      }

      const refresh = params.refresh ?? false;
      const silent = params.silent ?? false;
      const initialLoad = !hasLoadedRef.current;

      if (initialLoad && !silent) {
        setLoading(true);
      } else {
        setRefreshing(true);
      }
      setError(null);

      loadControllerRef.current?.abort();
      const controller = new AbortController();
      loadControllerRef.current = controller;

      try {
        const detail = await getStrategyRuntimeSnapshot(token, { strategyId, refresh });
        if (controller.signal.aborted || !mountedRef.current) {
          return;
        }
        const mapped = mapRuntimeSnapshot(detail, strategyName);
        setRuntime(mapped.runtime);
        setChildren(mapped.children);
        setSelections(mapped.selections);
        setOverrides(mapped.overrides);
        hasLoadedRef.current = true;
      } catch (caughtError) {
        if (controller.signal.aborted || !mountedRef.current) {
          return;
        }
        const message = caughtError instanceof Error ? caughtError.message : '加载失败';
        setError(message);
      } finally {
        if (!controller.signal.aborted && mountedRef.current) {
          setLoading(false);
          setRefreshing(false);
        }
      }
    },
    [strategyId, token, strategyName, resetState]
  );

  useEffect(() => {
    if (!strategyId || !token) {
      resetState();
      return;
    }
    void loadData();
  }, [strategyId, token, loadData, resetState]);

  useEffect(() => {
    if (!strategyId || !token) {
      return undefined;
    }
    const interval = window.setInterval(() => {
      void loadData({ refresh: true, silent: true });
    }, Math.max(5000, pollIntervalMs));
    return () => {
      window.clearInterval(interval);
    };
  }, [strategyId, token, loadData, pollIntervalMs]);

  const refresh = useCallback(async () => {
    await loadData({ refresh: true });
  }, [loadData]);

  const submitOverrides = useCallback(
    async (symbols: string[]) => {
      if (!strategyId || !token) {
        throw new Error('缺少策略身份信息，无法提交覆盖列表');
      }
      const normalized = normaliseSymbols(symbols);
      submitControllerRef.current?.abort();
      const controller = new AbortController();
      submitControllerRef.current = controller;
      setSubmitting(true);
      setError(null);

      try {
        const endpoint = `/strategy/${encodeURIComponent(strategyId)}/children`;
        const response = await fetch(resolveRequestUrl(endpoint), {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            Authorization: `Bearer ${token}`
          },
          body: JSON.stringify({ symbols: normalized }),
          signal: controller.signal
        });

        if (!response.ok) {
          const text = await response.text();
          throw new Error(text || '提交失败');
        }

        if (!controller.signal.aborted) {
          setOverrides(normalized);
        }

        await loadData({ refresh: true, silent: true });
      } catch (caughtError) {
        if (controller.signal.aborted) {
          return;
        }
        const message = caughtError instanceof Error ? caughtError.message : '提交失败';
        setError(message);
        throw caughtError;
      } finally {
        if (!controller.signal.aborted && mountedRef.current) {
          setSubmitting(false);
        }
      }
    },
    [strategyId, token, loadData]
  );

  const result = useMemo<UseScannerChildrenResult>(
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

  return result;
}

export default useScannerChildren;
