import { useCallback, useEffect, useMemo, useState } from 'react';
import Modal from './Modal';
import styles from './MarketDataModal.module.css';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import type { SymbolInfo } from '@features/dashboard/types';
import { addToast } from '@store/slices/toastSlice';
import { fetchMarketDirectory } from '@services/marketDirectoryApi';
import {
  fetchMarketDataRangesBySymbol,
  requestHistoricalBackfill,
  type MarketDataCoverageResult,
  type MarketDataCoverageStats
} from '@services/marketDataAdminApi';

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

function MarketDataModal({ open, onClose }: MarketDataModalProps) {
  const dispatch = useAppDispatch();
  const token = useAppSelector((state) => state.auth.token);
  const storeSymbols = useAppSelector((state) => state.market.symbols);
  const [symbols, setSymbols] = useState<SymbolInfo[]>([]);
  const [selectedSymbol, setSelectedSymbol] = useState<string>('');
  const [interval] = useState<string>('1m');
  const [coverage, setCoverage] = useState<MarketDataCoverageResult | null>(null);
  const [loading, setLoading] = useState(false);
  const [directoryLoading, setDirectoryLoading] = useState(false);
  const [backfilling, setBackfilling] = useState(false);
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [selectedInterval, setSelectedInterval] = useState<'1s' | '1m' | '5m'>('1m');
  const [durationYears, setDurationYears] = useState<number>(10);
  const [error, setError] = useState<string | null>(null);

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

  useEffect(() => {
    if (!open) {
      setConfirmOpen(false);
    }
  }, [open]);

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

  const handleDirectoryRefresh = useCallback(() => {
    if (!token) {
      setError('当前会话缺少认证信息');
      return;
    }
    setDirectoryLoading(true);
    void fetchMarketDirectory(token)
      .then((result) => {
        setSymbols(result.symbols);
        if (result.symbols.length) {
          const firstSymbol = result.symbols[0].symbol;
          setSelectedSymbol((previous) => (previous && result.symbols.some((item) => item.symbol === previous) ? previous : firstSymbol));
        }
      })
      .catch((err: unknown) => {
        const message = err instanceof Error ? err.message : '刷新行情目录失败';
        setError(message);
      })
      .finally(() => {
        setDirectoryLoading(false);
      });
  }, [token]);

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
    void requestHistoricalBackfill(token, payload)
      .then(() => {
        dispatch(
          addToast({
            message: `已提交 ${selectedSymbol} 的补录请求`,
            variant: 'success',
            preventDuplicates: true
          })
        );
        setConfirmOpen(false);
        return loadCoverage(selectedSymbol, true);
      })
      .then(() => {
        setError(null);
      })
      .catch((err: unknown) => {
        const message = err instanceof Error ? err.message : '补录请求失败';
        setError(message);
        dispatch(
          addToast({
            message: `补录失败：${message}`,
            variant: 'error'
          })
        );
      })
      .finally(() => {
        setBackfilling(false);
      });
  }, [currentSymbol, dispatch, durationYears, loadCoverage, selectedInterval, selectedSymbol, token]);

  const handleBackfillOpen = useCallback(() => {
    if (!selectedSymbol || !token) {
      return;
    }
    setConfirmOpen(true);
  }, [selectedSymbol, token]);

  const renderStatsCard = (title: string, stats: MarketDataCoverageStats | null) => (
    <div className={styles.statCard}>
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
          <span className={styles.statValue}>{formatNumber(stats?.fileCount)}</span>
        </div>
        <div className={styles.statRow}>
          <span className={styles.statLabel}>累计体积</span>
          <span className={styles.statValue}>{formatBytes(stats?.totalSize)}</span>
        </div>
        <div className={styles.statRow}>
          <span className={styles.statLabel}>记录条数</span>
          <span className={styles.statValue}>{formatNumber(stats?.recordCount ?? null)}</span>
        </div>
        <div className={styles.statRow}>
          <span className={styles.statLabel}>成交量</span>
          <span className={styles.statValue}>{formatNumber(stats?.totalVolume ?? null)}</span>
        </div>
      </div>
    </div>
  );

  return (
    <Modal
      open={open}
      onClose={onClose}
      title="行情数据覆盖"
      subtitle="查看行情存档范围、刷新目录并发起历史补录"
      size="lg"
    >
      <div className={styles.container}>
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
        {error ? <div className={styles.errorBanner}>{error}</div> : null}
        <div className={styles.statsGrid}>
          {renderStatsCard('K 线数据', coverage?.bars ?? null)}
          {renderStatsCard('DOM 数据', coverage?.dom ?? null)}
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
              {backfilling ? '提交中…' : '确认'}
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
