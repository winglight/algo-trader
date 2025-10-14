import { useEffect, useMemo, useState } from 'react';
import type {
  DomSignal,
  DomTrendPoint,
  MarketAvailability,
  MarketBar,
  MarketFallbackMode,
  MarketSubscriptionState,
  MarketTickerSnapshot,
  PositionItem,
  RiskRuleItem,
  SymbolInfo,
  TimeframeOption
} from '../types';
import type { SaveRiskRuleArgs } from '@store/thunks/riskRules';
import CandlestickChart, { PriceOverlay } from './CandlestickChart';
import DomTrendChart from './DomTrendChart';
import SymbolCombobox from './SymbolCombobox';
import styles from './MarketMonitorPanel.module.css';
import { formatPriceWithTick } from '../utils/priceFormatting';

interface MarketMonitorPanelProps {
  symbols: SymbolInfo[];
  selectedSymbol: string;
  timeframes: TimeframeOption[];
  selectedTimeframe: string;
  bars: MarketBar[];
  ticker: MarketTickerSnapshot | null;
  availability: MarketAvailability | null;
  fallbackMode: MarketFallbackMode | null;
  subscription: MarketSubscriptionState;
  monitorActive: boolean;
  domSeries: DomTrendPoint[];
  signals: DomSignal[];
  selectedDuration: string;
  position: PositionItem | null;
  riskRule: RiskRuleItem | null;
  riskRuleSaving: boolean;
  lastSavedRuleId?: string;
  onSymbolChange: (symbol: string) => void;
  onTimeframeChange: (timeframe: string) => void;
  onToggleMonitor: () => void;
  onRefresh: () => void;
  onDurationChange: (duration: string) => void;
  onSaveRiskRule: (input: SaveRiskRuleArgs) => void;
  onToggleRiskRule: (rule: RiskRuleItem, enabled: boolean) => void;
  onQuickClosePosition?: (symbol: string, position: PositionItem) => void;
  onQuickReversePosition?: (symbol: string, position: PositionItem) => void;
}

const DURATION_OPTIONS = [
  { value: '6H', label: '近 6 小时' },
  { value: '12H', label: '近 12 小时' },
  { value: '1D', label: '近 1 天' },
  { value: '1W', label: '近 1 周' },
  { value: '1M', label: '近 1 个月' }
];

const numberFormatter = new Intl.NumberFormat('en-US', {
  minimumFractionDigits: 2,
  maximumFractionDigits: 2
});

const currencyFormatter = new Intl.NumberFormat('en-US', {
  style: 'currency',
  currency: 'USD',
  minimumFractionDigits: 2,
  maximumFractionDigits: 2
});

const formatNumber = (value: number | null | undefined, fractionDigits = 2): string => {
  if (value === null || value === undefined || Number.isNaN(value)) {
    return '—';
  }
  if (fractionDigits !== 2) {
    return value.toFixed(fractionDigits);
  }
  return numberFormatter.format(value);
};

const formatPercent = (value: number | null | undefined): string => {
  if (value === null || value === undefined || Number.isNaN(value)) {
    return '—';
  }
  const sign = value > 0 ? '+' : '';
  return `${sign}${value.toFixed(2)}%`;
};

const formatCurrency = (value: number | null | undefined): string => {
  if (value === null || value === undefined || Number.isNaN(value)) {
    return '—';
  }
  return currencyFormatter.format(value);
};

const formatQuantity = (value: number | null | undefined): string => {
  if (value === null || value === undefined || Number.isNaN(value)) {
    return '—';
  }
  return value.toLocaleString();
};

const formatVolume = (value: number | null | undefined): string => {
  if (value === null || value === undefined || Number.isNaN(value)) {
    return '—';
  }
  if (value >= 1_000_000) {
    return `${(value / 1_000_000).toFixed(2)}M`;
  }
  if (value >= 1_000) {
    return `${(value / 1_000).toFixed(2)}K`;
  }
  return value.toLocaleString();
};

const formatTimeRange = (value: MarketAvailability | null): string => {
  if (!value) {
    return '尚未从服务端获取到可用的历史行情范围';
  }
  if (value.status === 'missing') {
    if (value.pendingBackfill) {
      const jobHint = value.backfillJobId ? `（任务 ${value.backfillJobId.slice(0, 8)}）` : '';
      return `本地暂无 ${value.symbol} ${value.timeframe} 数据，已自动提交回补${jobHint}`;
    }
    const start = value.suggestedStart ? new Date(value.suggestedStart).toLocaleString() : '—';
    const end = value.suggestedEnd ? new Date(value.suggestedEnd).toLocaleString() : '—';
    return `本地暂无 ${value.symbol} ${value.timeframe} 数据，建议回补 ${start} ~ ${end}`;
  }
  const start = value.start ? new Date(value.start).toLocaleString() : '—';
  const end = value.end ? new Date(value.end).toLocaleString() : '—';
  return `覆盖区间：${start} ~ ${end} · 文件 ${value.fileCount ?? 0} 个`;
};

const formatSignalTime = (timestamp: number): string => {
  const date = new Date(timestamp);
  return date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
};

const parsePrice = (value: string): number | null => {
  const trimmed = value.trim();
  if (!trimmed) {
    return null;
  }
  const parsed = Number(trimmed);
  if (!Number.isFinite(parsed)) {
    return null;
  }
  return parsed;
};

const pickMetricValue = (rule: RiskRuleItem | null, keys: string[]): number | null => {
  if (!rule?.metrics?.metrics) {
    return null;
  }
  for (const key of keys) {
    const candidate = rule.metrics.metrics[key];
    if (typeof candidate === 'number' && Number.isFinite(candidate)) {
      return candidate;
    }
  }
  return null;
};

const resolveRiskPrice = (
  rule: RiskRuleItem | null,
  type: 'stopLoss' | 'takeProfit',
  position: PositionItem | null
): number | null => {
  if (!rule) {
    return null;
  }
  const metric = pickMetricValue(rule, type === 'stopLoss'
    ? ['stop_loss_price', 'sl_price', 'stop_loss']
    : ['take_profit_price', 'tp_price', 'take_profit']);
  if (metric != null) {
    return metric;
  }
  const base = position?.avgPrice;
  if (base == null || Number.isNaN(base)) {
    return null;
  }
  const offset = type === 'stopLoss' ? rule.stopLossOffset : rule.takeProfitOffset;
  if (offset == null || Number.isNaN(offset)) {
    return null;
  }
  return base + offset;
};

const computePnl = (position: PositionItem | null, currentPrice: number | null) => {
  if (!position || currentPrice === null || Number.isNaN(currentPrice)) {
    return { value: null as number | null, percent: null as number | null };
  }
  const quantity = Math.abs(position.quantity ?? 0);
  if (!quantity) {
    return { value: null, percent: null };
  }
  const avgPrice = position.avgPrice ?? 0;
  const direction = position.direction === 'long' ? 1 : -1;
  const pnlValue = (currentPrice - avgPrice) * quantity * direction;
  const base = avgPrice * quantity;
  const pnlPercent = base > 0 ? (pnlValue / base) * 100 : null;
  return { value: pnlValue, percent: pnlPercent };
};

interface DistributionMarker {
  key: 'low' | 'open' | 'close' | 'high';
  label: string;
  value: number | null;
  percent: number;
}

const clampPercent = (value: number | null, fallback: number): number => {
  if (value == null || Number.isNaN(value)) {
    return fallback;
  }
  return Math.max(0, Math.min(100, value));
};

const computeDistribution = (
  bars: MarketBar[],
  markerValues: { open: number | null; close: number | null }
) => {
  if (!bars.length) {
    return { low: null, high: null, markers: [] as DistributionMarker[] };
  }
  const lows = bars
    .map((bar) => bar.low)
    .filter((value): value is number => typeof value === 'number' && Number.isFinite(value));
  const highs = bars
    .map((bar) => bar.high)
    .filter((value): value is number => typeof value === 'number' && Number.isFinite(value));
  if (!lows.length || !highs.length) {
    return { low: null, high: null, markers: [] as DistributionMarker[] };
  }
  const low = Math.min(...lows);
  const high = Math.max(...highs);
  const range = high - low;
  const percentFor = (value: number | null): number | null => {
    if (value == null || Number.isNaN(value) || !Number.isFinite(value) || range <= 0) {
      return null;
    }
    return ((value - low) / range) * 100;
  };
  const markers: DistributionMarker[] = [
    { key: 'low', label: 'L', value: low, percent: 0 },
    {
      key: 'open',
      label: 'O',
      value: markerValues.open,
      percent: clampPercent(percentFor(markerValues.open), 0)
    },
    {
      key: 'close',
      label: 'C',
      value: markerValues.close,
      percent: clampPercent(percentFor(markerValues.close), 50)
    },
    { key: 'high', label: 'H', value: high, percent: 100 }
  ];
  return { low, high, markers };
};

function MarketMonitorPanel({
  symbols,
  selectedSymbol,
  timeframes,
  selectedTimeframe,
  bars,
  ticker,
  availability,
  fallbackMode,
  subscription,
  monitorActive,
  domSeries,
  signals,
  selectedDuration,
  position,
  riskRule,
  riskRuleSaving,
  lastSavedRuleId,
  onSymbolChange,
  onTimeframeChange,
  onToggleMonitor,
  onRefresh,
  onDurationChange,
  onSaveRiskRule,
  onToggleRiskRule,
  onQuickClosePosition,
  onQuickReversePosition
}: MarketMonitorPanelProps) {
  const latestBar = bars.length > 0 ? bars[bars.length - 1] : undefined;
  const previousBar = bars.length > 1 ? bars[bars.length - 2] : undefined;
  const lastPrice = ticker?.last ?? latestBar?.close ?? null;
  const referencePrice = ticker?.close ?? previousBar?.close ?? latestBar?.open ?? null;
  const fallbackPrice = position?.markPrice ?? null;
  const effectiveLastPrice = lastPrice ?? fallbackPrice;
  const subscriptionMeta = subscription.metadata;
  const subscriptionStatus = subscription.status;
  const subscriptionError = subscription.error;
  const changeValue =
    ticker?.change ??
    (effectiveLastPrice !== null && referencePrice !== null ? effectiveLastPrice - referencePrice : null);
  const changePercent =
    ticker?.changePercent ?? (changeValue !== null && referencePrice ? (changeValue / referencePrice) * 100 : null);

  const effectiveClosePrice = ticker?.last ?? latestBar?.close ?? null;
  const markPrice = position?.markPrice ?? effectiveClosePrice;
  const distribution = useMemo(
    () =>
      computeDistribution(bars, {
        open: latestBar?.open ?? null,
        close: effectiveClosePrice
      }),
    [bars, latestBar?.open, effectiveClosePrice]
  );
  const computedPnl = useMemo(() => computePnl(position, markPrice), [position, markPrice]);
  const livePnlValue = position?.pnl ?? computedPnl.value;
  const livePnlPercent = useMemo(() => {
    if (!position || livePnlValue == null || Number.isNaN(livePnlValue)) {
      return computedPnl.percent;
    }
    const quantity = Math.abs(position.quantity ?? 0);
    if (!quantity) {
      return computedPnl.percent;
    }
    const avg = position.avgPrice ?? null;
    if (avg == null || Number.isNaN(avg) || avg === 0) {
      return computedPnl.percent;
    }
    const base = avg * quantity;
    if (base === 0) {
      return computedPnl.percent;
    }
    return (livePnlValue / base) * 100;
  }, [computedPnl.percent, livePnlValue, position]);

  const resolvedStopLoss = useMemo(() => resolveRiskPrice(riskRule, 'stopLoss', position), [riskRule, position]);
  const resolvedTakeProfit = useMemo(() => resolveRiskPrice(riskRule, 'takeProfit', position), [riskRule, position]);

  const [stopLossInput, setStopLossInput] = useState('');
  const [takeProfitInput, setTakeProfitInput] = useState('');
  const [dirty, setDirty] = useState(false);

  const fixedRule = riskRule?.type === 'fixed';

  useEffect(() => {
    if (!fixedRule) {
      setStopLossInput('');
      setTakeProfitInput('');
      setDirty(false);
      return;
    }
    setStopLossInput(resolvedStopLoss != null ? resolvedStopLoss.toFixed(2) : '');
    setTakeProfitInput(resolvedTakeProfit != null ? resolvedTakeProfit.toFixed(2) : '');
    setDirty(false);
  }, [fixedRule, resolvedStopLoss, resolvedTakeProfit, riskRule?.id, selectedSymbol]);

  useEffect(() => {
    if (!lastSavedRuleId || !riskRule || lastSavedRuleId !== riskRule.id) {
      return;
    }
    if (!fixedRule) {
      return;
    }
    setDirty(false);
  }, [fixedRule, lastSavedRuleId, riskRule]);

  useEffect(() => {
    console.info('[MarketMonitorPanel] subscription state updated', subscription);
  }, [subscription]);

  useEffect(() => {
    console.info('[MarketMonitorPanel] ticker snapshot updated', ticker);
  }, [ticker]);

  useEffect(() => {
    const latestBar = bars.length > 0 ? bars[bars.length - 1] : null;
    console.info('[MarketMonitorPanel] bars updated', { count: bars.length, latestBar });
  }, [bars]);

  const stopLossPrice = fixedRule ? parsePrice(stopLossInput) : resolvedStopLoss;
  const takeProfitPrice = fixedRule ? parsePrice(takeProfitInput) : resolvedTakeProfit;

  const avgPrice = position?.avgPrice ?? null;
  const positionSymbol = position?.symbol ?? selectedSymbol;
  const stopLossPercent = avgPrice && stopLossPrice != null ? ((stopLossPrice - avgPrice) / avgPrice) * 100 : null;
  const takeProfitPercent = avgPrice && takeProfitPrice != null ? ((takeProfitPrice - avgPrice) / avgPrice) * 100 : null;

  const positionNotional =
    position && markPrice != null ? markPrice * Math.abs(position.quantity ?? 0) : null;

  const formattedMarkPrice = formatPriceWithTick(markPrice, positionSymbol);
  const formattedLastPrice = formatPriceWithTick(effectiveClosePrice, positionSymbol);
  const formattedAvgPrice = formatPriceWithTick(avgPrice, positionSymbol);
  const formattedLow = formatPriceWithTick(distribution.low, positionSymbol);
  const formattedHigh = formatPriceWithTick(distribution.high, positionSymbol);
  const changeValueClass =
    changeValue != null && !Number.isNaN(changeValue)
      ? changeValue >= 0
        ? styles.metricPositive
        : styles.metricNegative
      : '';
  const changePercentClass =
    changePercent != null && !Number.isNaN(changePercent)
      ? changePercent >= 0
        ? styles.metricPositive
        : styles.metricNegative
      : '';

  const overlays = useMemo<PriceOverlay[]>(() => {
    const next: PriceOverlay[] = [];
    if (effectiveLastPrice !== null && Number.isFinite(effectiveLastPrice)) {
      next.push({
        id: 'last-price',
        price: effectiveLastPrice,
        label: `最新 ${formatNumber(effectiveLastPrice)}`,
        color: '#f59e0b'
      });
    }
    if (position?.avgPrice != null && Number.isFinite(position.avgPrice)) {
      next.push({
        id: 'avg-price',
        price: position.avgPrice,
        label: `成本 ${formatNumber(position.avgPrice)}`,
        color: '#c084fc'
      });
    }
    if (stopLossPrice != null && Number.isFinite(stopLossPrice)) {
      next.push({
        id: 'stop-loss',
        price: stopLossPrice,
        label: `SL ${formatNumber(stopLossPrice)}`,
        color: '#f87171',
        dashed: true,
        draggable: Boolean(fixedRule && position),
        onDrag: fixedRule
          ? (price) => {
              setStopLossInput(price.toFixed(2));
              setDirty(true);
            }
          : undefined
      });
    }
    if (takeProfitPrice != null && Number.isFinite(takeProfitPrice)) {
      next.push({
        id: 'take-profit',
        price: takeProfitPrice,
        label: `TP ${formatNumber(takeProfitPrice)}`,
        color: '#60a5fa',
        dashed: true,
        draggable: Boolean(fixedRule && position),
        onDrag: fixedRule
          ? (price) => {
              setTakeProfitInput(price.toFixed(2));
              setDirty(true);
            }
          : undefined
      });
    }
    return next;
  }, [effectiveLastPrice, fixedRule, position, stopLossPrice, takeProfitPrice]);

  const distributionMarkers = useMemo(
    () =>
      distribution.markers.map((marker) => {
        let value: string;
        if (marker.key === 'low') {
          value = formattedLow;
        } else if (marker.key === 'high') {
          value = formattedHigh;
        } else if (marker.key === 'close') {
          value = formattedLastPrice;
        } else {
          value = formatPriceWithTick(marker.value, positionSymbol);
        }
        return { ...marker, displayValue: value };
      }),
    [distribution.markers, formattedHigh, formattedLastPrice, formattedLow, positionSymbol]
  );

  const domSummary = useMemo(() => {
    if (domSeries.length === 0) {
      return {
        imbalance: 0,
        momentum: 0,
        avg: 0,
        stability: 0
      };
    }
    const lastPoint = domSeries[domSeries.length - 1];
    const recentWindow = domSeries.slice(-60);
    const avg = recentWindow.reduce((acc, point) => acc + point.imbalanceRatio, 0) / recentWindow.length;
    const variance =
      recentWindow.reduce((acc, point) => acc + Math.pow(point.imbalanceRatio - avg, 2), 0) / recentWindow.length;
    const stability = Math.max(0, 1 - Math.min(1, Math.sqrt(variance) * 4));
    return {
      imbalance: lastPoint.imbalanceRatio,
      momentum: lastPoint.momentum,
      avg,
      stability
    };
  }, [domSeries]);

  const signalSummary = useMemo(() => {
    if (signals.length === 0) {
      return { buy: 0, sell: 0 };
    }
    return signals.reduce(
      (acc, signal) => {
        if (signal.type === 'buy') {
          acc.buy += 1;
        } else {
          acc.sell += 1;
        }
        return acc;
      },
      { buy: 0, sell: 0 }
    );
  }, [signals]);

  const canSave = Boolean(
    fixedRule &&
      position &&
      (dirty || stopLossPrice !== resolvedStopLoss || takeProfitPrice !== resolvedTakeProfit)
  );

  const handleSaveRules = () => {
    if (!fixedRule || !riskRule || !position) {
      return;
    }
    const avg = position.avgPrice ?? 0;
    const stopLossOffset = stopLossPrice != null ? stopLossPrice - avg : null;
    const takeProfitOffset = takeProfitPrice != null ? takeProfitPrice - avg : null;
    onSaveRiskRule({
      ruleId: riskRule.id,
      symbol: riskRule.symbol ?? selectedSymbol,
      enabled: riskRule.enabled,
      type: 'fixed',
      stopLossOffset,
      takeProfitOffset,
      trailingDistance: riskRule.trailingDistance ?? null,
      trailingPercent: riskRule.trailingPercent ?? null,
      maxTimeSpan: riskRule.maxTimeSpan ?? null,
      positionLimit: riskRule.positionLimit ?? null,
      lossLimit: riskRule.lossLimit ?? null,
      notes: riskRule.notes ?? null,
      atrConfig: riskRule.atrConfig ?? null
    });
  };

  const handleToggleRule = () => {
    if (!riskRule) {
      return;
    }
    onToggleRiskRule(riskRule, !riskRule.enabled);
  };

  const handleQuickClose = () => {
    if (position && onQuickClosePosition) {
      onQuickClosePosition(selectedSymbol, position);
    }
  };

  const handleQuickReverse = () => {
    if (position && onQuickReversePosition) {
      onQuickReversePosition(selectedSymbol, position);
    }
  };

  return (
    <section className={styles.panel}>
      <div className={styles.toolbar}>
        <div className={styles.toolbarLeft}>
          <div className={styles.symbolCluster}>
            <SymbolCombobox value={selectedSymbol} symbols={symbols} onChange={onSymbolChange} />
          </div>
          <div className={styles.toolbarGroup}>
            {timeframes.map((timeframe) => (
              <button
                key={timeframe.value}
                type="button"
                className={`${styles.compactButton} ${
                  timeframe.value === selectedTimeframe ? styles.compactButtonActive : ''
                }`.trim()}
                onClick={() => onTimeframeChange(timeframe.value)}
              >
                {timeframe.label}
              </button>
            ))}
          </div>
          <div className={styles.toolbarGroup}>
            {DURATION_OPTIONS.map((option) => (
              <button
                key={option.value}
                type="button"
                className={`${styles.compactButton} ${
                  option.value === selectedDuration ? styles.compactButtonActive : ''
                }`.trim()}
                onClick={() => onDurationChange(option.value)}
              >
                {option.label}
              </button>
            ))}
          </div>
        </div>
        <div className={styles.toolbarActions}>
          <button type="button" className={styles.actionButton} onClick={onRefresh}>
            刷新
          </button>
          <button
            type="button"
            className={`${styles.actionButton} ${styles.monitorButton} ${
              monitorActive ? styles.monitorActive : styles.monitorInactive
            }`.trim()}
            onClick={onToggleMonitor}
            aria-pressed={monitorActive}
            aria-label={monitorActive ? '停止监控' : '开启监控'}
          >
            <span className={styles.monitorIndicator} aria-hidden="true" />
            监控
          </button>
          <div className={styles.toolbarQuickActions}>
            <button
              type="button"
              className={styles.quickButton}
              onClick={handleQuickClose}
              disabled={!position}
            >
              Cls P
            </button>
            <button
              type="button"
              className={styles.quickButton}
              onClick={handleQuickReverse}
              disabled={!position}
            >
              Rev O
            </button>
          </div>
        </div>
      </div>
      <div className={styles.body}>
        {!monitorActive ? (
          <div className={styles.monitorPaused}>
            当前监控已暂停，点击“监控”按钮将重新请求 DOM 指标与 K 线数据并恢复实时订阅。
          </div>
        ) : null}
        <div className={styles.summaryGrid}>
          <div className={`${styles.statusCard} ${styles.summaryCard}`}>
            <div className={styles.summaryHeader}>
              <span className={styles.statusLabel}>Today&apos;s change</span>
              <div className={styles.summaryValues}>
                <span className={`${styles.statusValue} ${changeValueClass}`.trim()}>{formatCurrency(changeValue)}</span>
                <span className={`${styles.statusSub} ${changePercentClass}`.trim()}>{formatPercent(changePercent)}</span>
              </div>
            </div>
          <div className={styles.summaryDistribution}>
            <span className={styles.statusLabel}>Intraday price distribution</span>
            <div className={styles.rangeTrack}>
              <div className={styles.rangeRail} />
              {distributionMarkers.map((marker) => (
                <div
                  key={marker.key}
                  className={`${styles.rangeMarker} ${styles[`rangeMarker${marker.key.charAt(0).toUpperCase() + marker.key.slice(1)}`] ?? ''}`.trim()}
                  style={{ left: `${marker.percent}%` }}
                >
                  <span className={styles.rangeMarkerDot} />
                  <span className={styles.rangeMarkerLabel}>{marker.label}</span>
                  <span className={styles.rangeMarkerValue}>{marker.displayValue}</span>
                </div>
              ))}
            </div>
          </div>
        </div>
        <div className={styles.positionCard}>
          <div className={styles.statusLabel}>Position</div>
          <div className={styles.positionHeadline}>
              {position
                ? `${position.direction === 'long' ? 'Long' : 'Short'} ${formatQuantity(Math.abs(position.quantity ?? 0))}`
                : 'No position'}
            </div>
          <div className={styles.positionSubValue}>{formatCurrency(positionNotional)}</div>
          <div className={styles.positionLines}>
            <div className={styles.positionLine}>
              <span>Current Price</span>
              <span className={styles.currentPriceValue}>{formattedMarkPrice}</span>
            </div>
            <div className={styles.positionLine}>
              <span>Average cost</span>
              <span className={styles.averagePriceValue}>{formattedAvgPrice}</span>
            </div>
          </div>
          <div className={styles.positionMetrics}>
            <div className={styles.positionMetricRow}>
              <span className={styles.positionMetricLabel}>浮动盈亏</span>
              <div className={styles.positionMetricValueGroup}>
                <span
                  className={`${styles.pnlValue} ${
                    livePnlValue == null
                      ? ''
                      : livePnlValue >= 0
                        ? styles.pnlPositive
                        : styles.pnlNegative
                  }`.trim()}
                >
                  {formatCurrency(livePnlValue)}
                </span>
                <span className={styles.pnlPercent}>{formatPercent(livePnlPercent)}</span>
              </div>
            </div>
            <div className={styles.positionMetricRow}>
              <span className={styles.positionMetricLabel}>最新价</span>
              <span className={styles.positionMetricValue}>{formattedLastPrice}</span>
            </div>
          </div>
        </div>
          <div className={styles.riskCard}>
            <div className={styles.riskHeader}>
              <span>Risk Rules</span>
              <label className={styles.switch}>
                <input
                  type="checkbox"
                  checked={Boolean(riskRule?.enabled)}
                  onChange={handleToggleRule}
                  disabled={!riskRule}
                />
                <span>Activate</span>
              </label>
            </div>
            <div className={styles.riskMeta}>
              {riskRule
                ? `类型：${riskRule.type === 'trailing' ? 'Trail' : 'Fixed'}${riskRule.enabled ? '' : ' · 未启用'}`
                : '当前未配置专属风险规则'}
            </div>
            <div className={styles.riskFields}>
              <div className={styles.riskField}>
                <span className={styles.riskLabel}>Stop-loss</span>
                <div className={styles.riskControl}>
                  {fixedRule ? (
                    <input
                      type="number"
                      className={styles.riskInput}
                      value={stopLossInput}
                      step="0.01"
                      placeholder="—"
                      onChange={(event) => {
                        setStopLossInput(event.target.value);
                        setDirty(true);
                      }}
                      disabled={!position}
                    />
                  ) : (
                    <span className={styles.readonlyValue}>{formatNumber(resolvedStopLoss)}</span>
                  )}
                  <span className={styles.riskPercent}>{formatPercent(stopLossPercent)}</span>
                </div>
              </div>
              <div className={styles.riskField}>
                <span className={styles.riskLabel}>Take-profit</span>
                <div className={styles.riskControl}>
                  {fixedRule ? (
                    <input
                      type="number"
                      className={styles.riskInput}
                      value={takeProfitInput}
                      step="0.01"
                      placeholder="—"
                      onChange={(event) => {
                        setTakeProfitInput(event.target.value);
                        setDirty(true);
                      }}
                      disabled={!position}
                    />
                  ) : (
                    <span className={styles.readonlyValue}>{formatNumber(resolvedTakeProfit)}</span>
                  )}
                  <span className={styles.riskPercent}>{formatPercent(takeProfitPercent)}</span>
                </div>
              </div>
            </div>
            <div className={styles.riskActions}>
              <button
                type="button"
                className={styles.saveButton}
                onClick={handleSaveRules}
                disabled={!canSave || riskRuleSaving}
              >
                Save Rules
              </button>
            </div>
          </div>
        </div>
        <div className={styles.domSection}>
          <div className={styles.domChartBlock}>
            <div className={styles.sectionTitle}>
              <span>DOM 趋势</span>
              <div className={styles.domLegend}>
                <span className={styles.legendItem}>
                  <span className={styles.legendSwatch} style={{ background: 'rgba(59, 130, 246, 0.85)' }} />
                  买卖盘失衡
                </span>
                <span className={styles.legendItem}>
                  <span className={styles.legendSwatch} style={{ background: 'rgba(34, 197, 94, 0.55)' }} />
                  动能柱
                </span>
              </div>
            </div>
            <DomTrendChart data={domSeries} />
            <div className={styles.domIndicators}>
              <div className={styles.domIndicatorCard}>
                <span className={styles.domIndicatorLabel}>当前失衡</span>
                <span className={styles.domIndicatorValue}>{formatPercent(domSummary.imbalance * 100)}</span>
              </div>
              <div className={styles.domIndicatorCard}>
                <span className={styles.domIndicatorLabel}>动能变化</span>
                <span className={styles.domIndicatorValue}>{formatNumber(domSummary.momentum * 100, 2)}</span>
              </div>
              <div className={styles.domIndicatorCard}>
                <span className={styles.domIndicatorLabel}>近 60 次均值</span>
                <span className={styles.domIndicatorValue}>{formatPercent(domSummary.avg * 100)}</span>
              </div>
              <div className={styles.domIndicatorCard}>
                <span className={styles.domIndicatorLabel}>趋势稳定度</span>
                <span className={styles.domIndicatorValue}>{formatPercent(domSummary.stability * 100)}</span>
              </div>
            </div>
          </div>
          <aside className={styles.signalPanel}>
            <div className={styles.signalHeader}>
              <span>信号快照</span>
              <span className={styles.signalSummary}>
                多头 {signalSummary.buy} · 空头 {signalSummary.sell}
              </span>
            </div>
            <div className={styles.signalList}>
              {signals.length === 0 ? (
                <div className={styles.signalSummary}>暂无信号，等待 DOM 指标触发。</div>
              ) : (
                signals
                  .slice()
                  .reverse()
                  .map((signal) => (
                    <div
                      key={signal.id}
                      className={`${styles.signalItem} ${
                        signal.type === 'buy' ? styles.signalBuy : styles.signalSell
                      }`.trim()}
                    >
                      <div className={styles.signalMeta}>
                        <span>{signal.text}</span>
                        <span className={styles.signalStrength}>
                          {formatSignalTime(signal.timestamp)} · 强度 {formatPercent(signal.strength * 100)} · 动能Δ
                          {formatNumber(signal.momentum * 100, 2)}
                        </span>
                      </div>
                    </div>
                  ))
              )}
            </div>
          </aside>
        </div>
        <div className={styles.chartStack}>
          <div className={styles.chartHeader}>
            <span>价格蜡烛图（含成交量）</span>
            <div className={styles.subscriptionStatusBlock}>
              <span>
                {fallbackMode === 'http-polling'
                  ? '实时性降低：已切换为 HTTP 轮询'
                  : '实时模式：WebSocket'}
              </span>
              {subscriptionStatus === 'pending' ? (
                <span className={styles.subscriptionPending}>
                  正在订阅 {subscriptionMeta?.symbol ?? selectedSymbol}…
                </span>
              ) : null}
              {subscriptionStatus === 'ready' ? (
                <span className={styles.subscriptionMeta}>
                  实时订阅已激活
                  {subscriptionMeta?.symbol ? ` · ${subscriptionMeta.symbol}` : ''}
                  {subscriptionMeta?.timeframe ? ` · ${subscriptionMeta.timeframe}` : ''}
                  {subscriptionMeta?.id ? ` · ID ${subscriptionMeta.id}` : ''}
                </span>
              ) : null}
              {subscriptionStatus === 'failed' ? (
                <span className={styles.subscriptionError}>
                  订阅失败：{subscriptionError ?? '请切换至轮询或稍后再试'}
                </span>
              ) : null}
            </div>
          </div>
          <CandlestickChart bars={bars} overlays={overlays} />
          <div className={styles.availability}>{formatTimeRange(availability)}</div>
          <div className={styles.chartFooter}>
            <div className={styles.footerCard}>
              <span className={styles.footerLabel}>参考价</span>
              <span className={styles.footerValue}>{formatNumber(referencePrice)}</span>
            </div>
            <div className={styles.footerCard}>
              <span className={styles.footerLabel}>最高 / 最低</span>
              <span className={styles.footerValue}>
                {formatNumber(latestBar?.high)} / {formatNumber(latestBar?.low)}
              </span>
            </div>
            <div className={styles.footerCard}>
              <span className={styles.footerLabel}>成交量</span>
              <span className={styles.footerValue}>{formatVolume(latestBar?.volume ?? ticker?.lastSize ?? null)}</span>
            </div>
            <div className={styles.footerCard}>
              <span className={styles.footerLabel}>买卖盘失衡</span>
              <span className={styles.footerValue}>{formatPercent(domSummary.avg * 100)}</span>
            </div>
          </div>
        </div>
      </div>
    </section>
  );
}

export default MarketMonitorPanel;
