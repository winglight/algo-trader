import type { FormEvent } from 'react';
import { useEffect, useMemo, useState, useCallback } from 'react';
import clsx from 'clsx';
import type {
  ScannerChildViewModel,
  ScannerRuntimeViewModel,
  ScannerSelectionViewModel
} from '../../../../types/strategies';
import styles from './ScannerChildrenTab.module.css';

interface ScannerChildrenTabProps {
  strategyId: string | null;
  strategyName: string | null;
  runtime: ScannerRuntimeViewModel | null;
  childItems: ScannerChildViewModel[];
  selections: ScannerSelectionViewModel[];
  overrides: string[];
  loading: boolean;
  refreshing: boolean;
  submitting: boolean;
  error: string | null;
  onRefresh: () => Promise<void>;
  onSubmitOverrides: (symbols: string[]) => Promise<void>;
  streaming?: boolean;
  onRetrySubscription?: (symbol: string | null) => Promise<void>;
}

const formatNumber = (value: number | null, digits = 2): string => {
  if (value == null || Number.isNaN(value)) {
    return '—';
  }
  return value.toLocaleString(undefined, {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits
  });
};

const formatInteger = (value: number | null): string => {
  if (value == null || Number.isNaN(value)) {
    return '—';
  }
  return Math.round(value).toLocaleString();
};

const formatCurrency = (value: number | null): string => {
  if (value == null || Number.isNaN(value)) {
    return '—';
  }
  const formatter = new Intl.NumberFormat(undefined, {
    style: 'currency',
    currency: 'USD',
    maximumFractionDigits: 2
  });
  return formatter.format(value);
};

const formatPercent = (value: number | null): string => {
  if (value == null || Number.isNaN(value)) {
    return '—';
  }
  return `${value > 0 ? '+' : ''}${value.toFixed(2)}%`;
};

const formatDuration = (value: number | null): string => {
  if (value == null || Number.isNaN(value)) {
    return '—';
  }
  const totalSeconds = Math.max(0, Math.floor(value));
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  if (hours) {
    return `${hours}h ${minutes}m`;
  }
  if (minutes) {
    return `${minutes}m ${seconds}s`;
  }
  return `${seconds}s`;
};

const toBoolean = (value: unknown): boolean | null => {
  if (typeof value === 'boolean') {
    return value;
  }
  if (typeof value === 'string') {
    const normalized = value.trim().toLowerCase();
    if (!normalized) {
      return null;
    }
    if (['true', '1', 'yes', 'y', 'online', 'receiving', 'active'].includes(normalized)) {
      return true;
    }
    if (['false', '0', 'no', 'offline', 'stopped', 'inactive'].includes(normalized)) {
      return false;
    }
  }
  if (typeof value === 'number') {
    if (Number.isNaN(value)) {
      return null;
    }
    if (value === 1) {
      return true;
    }
    if (value === 0) {
      return false;
    }
  }
  return null;
};

const formatTimestamp = (value: string | null): string => {
  if (!value) {
    return '—';
  }
  const parsed = Date.parse(value);
  if (!Number.isFinite(parsed)) {
    return value;
  }
  return new Date(parsed).toLocaleString('zh-CN', { hour12: false });
};

const formatStatus = (value: string | null): string => {
  if (!value) {
    return '未知';
  }
  switch (value.toLowerCase()) {
    case 'running':
      return '运行中';
    case 'stopped':
      return '已停止';
    case 'starting':
      return '启动中';
    case 'error':
      return '异常';
    default:
      return value;
  }
};

const parseSymbolsInput = (value: string): string[] => {
  if (!value) {
    return [];
  }
  return Array.from(
    new Set(
      value
        .split(/[,\n\s]+/)
        .map((token) => token.trim())
        .filter((token) => Boolean(token))
        .map((token) => token.toUpperCase())
    )
  );
};

const STATUS_CLASS_MAP: Record<string, string> = {
  running: styles.statusRunning,
  stopped: styles.statusStopped,
  starting: styles.statusStarting,
  error: styles.statusError
};

const deriveDataFeedStatus = (
  child: ScannerChildViewModel
): { label: string; tone: 'ok' | 'warn' | 'error' | 'idle'; actionable: boolean } => {
  const metrics = child.metrics ?? {};
  const receiving = toBoolean(
    (metrics as Record<string, unknown>).is_receiving_data ??
      (metrics as Record<string, unknown>).receiving ??
      (metrics as Record<string, unknown>).receiving_data ??
      (metrics as Record<string, unknown>).isReceivingData
  );
  const awaiting = toBoolean(
    (metrics as Record<string, unknown>).awaiting_data ??
      (metrics as Record<string, unknown>).awaitingData
  );
  const statusTextCandidate = (() => {
    const raw =
      (metrics as Record<string, unknown>).data_feed_status ??
      (metrics as Record<string, unknown>).data_feed ??
      (metrics as Record<string, unknown>).subscription_status ??
      (metrics as Record<string, unknown>).feed_status;
    if (typeof raw === 'string') {
      const trimmed = raw.trim();
      return trimmed || null;
    }
    return null;
  })();
  if (receiving === true && awaiting !== true) {
    return { label: '正常', tone: 'ok', actionable: false };
  }
  if (receiving === false) {
    return { label: '数据中断', tone: 'error', actionable: true };
  }
  if (awaiting === true) {
    return { label: '等待数据', tone: 'warn', actionable: true };
  }
  if (statusTextCandidate) {
    const normalized = statusTextCandidate.toLowerCase();
    if (normalized.includes('offline') || normalized.includes('error')) {
      return { label: statusTextCandidate, tone: 'error', actionable: true };
    }
    if (normalized.includes('pending') || normalized.includes('await')) {
      return { label: statusTextCandidate, tone: 'warn', actionable: true };
    }
    if (normalized.includes('online') || normalized.includes('active')) {
      return { label: statusTextCandidate, tone: 'ok', actionable: false };
    }
    return { label: statusTextCandidate, tone: 'idle', actionable: false };
  }
  return { label: '未知', tone: 'idle', actionable: false };
};

function ScannerChildrenTab({
  strategyId,
  strategyName,
  runtime,
  childItems,
  selections,
  overrides,
  loading,
  refreshing,
  submitting,
  error,
  onRefresh,
  onSubmitOverrides,
  streaming = false,
  onRetrySubscription
}: ScannerChildrenTabProps) {
  const [symbolsInput, setSymbolsInput] = useState<string>('');
  const [localError, setLocalError] = useState<string | null>(null);
  const [refreshPending, setRefreshPending] = useState<boolean>(false);
  const [retryingMap, setRetryingMap] = useState<Record<string, boolean>>({});

  const topSelections = useMemo(() => selections.slice(0, 10), [selections]);
  const strategyLabel = strategyName || runtime?.strategyName || '—';
  const strategyIdentifier = strategyId || runtime?.strategyId || '—';
  const overviewStatus = runtime?.status ?? null;
  const statusClass = overviewStatus ? STATUS_CLASS_MAP[overviewStatus.toLowerCase()] : undefined;
  const streamingActive = useMemo(() => {
    if (streaming) {
      return true;
    }
    const metadata = runtime?.metadata;
    if (metadata && typeof metadata === 'object') {
      const record = metadata as Record<string, unknown>;
      const candidate = record.streaming ?? record.stream_active ?? record.streamEnabled;
      const resolved = toBoolean(candidate);
      if (resolved != null) {
        return resolved;
      }
    }
    return false;
  }, [streaming, runtime?.metadata]);

  const showLoadingBanner = loading && !refreshing;
  const showRefreshingHint = !loading && refreshing;
  const combinedError = error ?? localError;

  useEffect(() => {
    setSymbolsInput(overrides.join(', '));
  }, [overrides]);

  const handleRetrySubscription = useCallback(
    async (child: ScannerChildViewModel) => {
      if (!onRetrySubscription) {
        return;
      }
      const symbolKey = (child.symbol ?? child.id ?? '').toString().toUpperCase();
      if (!symbolKey) {
        return;
      }
      setRetryingMap((previous) => ({ ...previous, [symbolKey]: true }));
      try {
        await onRetrySubscription(child.symbol ?? child.id ?? null);
        setLocalError(null);
      } catch (retryError) {
        const message =
          retryError instanceof Error ? retryError.message : '重试订阅失败';
        setLocalError(message);
      } finally {
        setRetryingMap((previous) => {
          const next = { ...previous };
          delete next[symbolKey];
          return next;
        });
      }
    },
    [onRetrySubscription]
  );

  const handleSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const symbols = parseSymbolsInput(symbolsInput);
    try {
      await onSubmitOverrides(symbols);
      setLocalError(null);
    } catch (submitError) {
      const message = submitError instanceof Error ? submitError.message : '提交失败';
      setLocalError(message);
    }
  };

  const handleRefresh = async () => {
    setRefreshPending(true);
    try {
      await onRefresh();
      setLocalError(null);
    } catch (refreshError) {
      const message = refreshError instanceof Error ? refreshError.message : '刷新失败';
      setLocalError(message);
    } finally {
      setRefreshPending(false);
    }
  };

  return (
    <div className={styles.container}>
      <section className={styles.overviewSection}>
        <div className={styles.sectionHeader}>
          <h3 className={styles.sectionTitle}>运行概览</h3>
          <div className={styles.sectionActions}>
            <span
              className={clsx(
                styles.streamingBadge,
                streamingActive ? styles.streamingOn : styles.streamingOff
              )}
            >
              {streamingActive ? 'Streaming 已开启' : 'Streaming 已关闭'}
            </span>
            <button
              type="button"
              className={styles.refreshButton}
              onClick={handleRefresh}
              disabled={refreshing || refreshPending || loading}
            >
              {refreshing || refreshPending ? '刷新中…' : '刷新'}
            </button>
          </div>
        </div>
        <div className={styles.overviewGrid}>
          <div className={styles.overviewItem}>
            <span className={styles.overviewLabel}>父策略</span>
            <span className={styles.overviewValue}>{strategyLabel}</span>
            <span className={styles.overviewHint}>ID：{strategyIdentifier}</span>
          </div>
          <div className={styles.overviewItem}>
            <span className={styles.overviewLabel}>状态</span>
            <span className={clsx(styles.overviewValue, statusClass)}>{formatStatus(overviewStatus)}</span>
            {runtime?.triggerReason ? (
              <span className={styles.overviewHint}>原因：{runtime.triggerReason}</span>
            ) : null}
          </div>
          <div className={styles.overviewItem}>
            <span className={styles.overviewLabel}>Streaming</span>
            <span
              className={clsx(
                styles.overviewValue,
                streamingActive ? styles.statusRunning : styles.statusStopped
              )}
            >
              {streamingActive ? '已开启' : '已关闭'}
            </span>
          </div>
          <div className={styles.overviewItem}>
            <span className={styles.overviewLabel}>上次扫描</span>
            <span className={styles.overviewValue}>{formatTimestamp(runtime?.lastRun ?? runtime?.lastUpdated ?? null)}</span>
            {showRefreshingHint ? (
              <span className={styles.overviewHint}>正在刷新...</span>
            ) : null}
          </div>
          <div className={styles.overviewItem}>
            <span className={styles.overviewLabel}>候选数量</span>
            <span className={styles.overviewValue}>{formatInteger(runtime?.totalCandidates ?? null)}</span>
          </div>
          <div className={styles.overviewItem}>
            <span className={styles.overviewLabel}>最大子策略</span>
            <span className={styles.overviewValue}>{formatInteger(runtime?.maxChildren ?? null)}</span>
            {runtime?.selectionLimit != null ? (
              <span className={styles.overviewHint}>筛选上限：{formatInteger(runtime.selectionLimit)}</span>
            ) : null}
          </div>
          <div className={styles.overviewItem}>
            <span className={styles.overviewLabel}>调度</span>
            <span className={styles.overviewValue}>{runtime?.scheduleInterval ?? '—'}</span>
            {runtime?.scheduleTimezone ? (
              <span className={styles.overviewHint}>{runtime.scheduleTimezone}</span>
            ) : null}
          </div>
        </div>
        {showLoadingBanner ? <div className={styles.loadingBanner}>加载中...</div> : null}
        {combinedError ? <div className={styles.errorBanner}>{combinedError}</div> : null}
      </section>

      <div className={styles.columns}>
        <section className={styles.card}>
          <div className={styles.cardHeader}>筛选结果（Top 10）</div>
          {topSelections.length ? (
            <table className={styles.table}>
              <thead>
                <tr>
                  <th>排名</th>
                  <th>Symbol</th>
                  <th>评分</th>
                  <th>涨跌幅</th>
                  <th>成交量</th>
                </tr>
              </thead>
              <tbody>
                {topSelections.map((selection) => (
                  <tr key={selection.symbol}>
                    <td>{selection.rank != null ? formatInteger(selection.rank) : '—'}</td>
                    <td>{selection.symbol}</td>
                    <td>{selection.score != null ? formatNumber(selection.score, 3) : '—'}</td>
                    <td>{selection.changePercent != null ? formatPercent(selection.changePercent) : '—'}</td>
                    <td>{selection.volume != null ? formatInteger(selection.volume) : '—'}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          ) : (
            <div className={styles.emptyState}>暂无筛选结果</div>
          )}
        </section>

        <section className={styles.card}>
          <div className={styles.cardHeader}>活跃子策略</div>
          {childItems.length ? (
            <table className={styles.table}>
              <thead>
                <tr>
                  <th>子策略</th>
                  <th>Symbol</th>
                  <th>状态</th>
                  <th>数据订阅</th>
                  <th>实时 PnL</th>
                  <th>交易数</th>
                  <th>运行时长</th>
                  <th>更新</th>
                </tr>
              </thead>
              <tbody>
                {childItems.map((child) => {
                  const dataFeed = deriveDataFeedStatus(child);
                  const symbolKey = (child.symbol ?? child.id ?? '').toString().toUpperCase();
                  const retrying = retryingMap[symbolKey] === true;
                  const canRetry = dataFeed.actionable && Boolean(onRetrySubscription);
                  return (
                    <tr key={child.id}>
                      <td>
                        <div className={styles.childName}>{child.name}</div>
                        {child.originFile ? (
                          <div className={styles.childMeta}>{child.originFile}</div>
                        ) : null}
                      </td>
                      <td>{child.symbol ?? '—'}</td>
                      <td>{formatStatus(child.status)}</td>
                      <td>
                        <div
                          className={clsx(
                            styles.feedStatus,
                            dataFeed.tone === 'ok'
                              ? styles.feedOk
                              : dataFeed.tone === 'warn'
                                ? styles.feedWarn
                                : dataFeed.tone === 'error'
                                  ? styles.feedError
                                  : styles.feedIdle
                          )}
                        >
                          {dataFeed.label}
                        </div>
                        {canRetry ? (
                          <button
                            type="button"
                            className={styles.retryButton}
                            onClick={() => {
                              void handleRetrySubscription(child);
                            }}
                            disabled={retrying}
                          >
                            {retrying ? '重试中…' : '重试订阅'}
                          </button>
                        ) : null}
                      </td>
                      <td>{formatCurrency(child.pnl)}</td>
                      <td>{child.trades != null ? formatInteger(child.trades) : '—'}</td>
                      <td>{formatDuration(child.runtimeSeconds)}</td>
                      <td>{formatTimestamp(child.updatedAt)}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          ) : (
            <div className={styles.emptyState}>暂无活跃子策略</div>
          )}
        </section>
      </div>

      <section className={styles.card}>
        <div className={styles.cardHeader}>手动覆盖子策略</div>
        <form className={styles.form} onSubmit={handleSubmit}>
          <label className={styles.inputLabel} htmlFor="scanner-override-input">
            输入 Symbol 列表（逗号或空格分隔）
          </label>
          <textarea
            id="scanner-override-input"
            className={styles.textArea}
            value={symbolsInput}
            onChange={(event) => setSymbolsInput(event.target.value)}
            placeholder="例如：AAPL, MSFT, TSLA"
            disabled={submitting}
          />
          <div className={styles.formFooter}>
            <button type="submit" className={styles.submitButton} disabled={submitting}>
              {submitting ? '提交中…' : '提交覆盖列表'}
            </button>
            <div className={styles.tagList}>
              {overrides.length ? (
                overrides.map((symbol) => (
                  <span key={symbol} className={styles.tag}>
                    {symbol}
                  </span>
                ))
              ) : (
                <span className={styles.tagPlaceholder}>当前未设置覆盖列表</span>
              )}
            </div>
          </div>
        </form>
      </section>
    </div>
  );
}

export default ScannerChildrenTab;
