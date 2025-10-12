import { useMemo } from 'react';
import type {
  DepthSnapshot,
  DomSignal,
  DomTrendPoint,
  MarketAvailability,
  MarketBar,
  MarketFallbackMode,
  MarketTickerSnapshot,
  SymbolInfo,
  TimeframeOption
} from '../types';
import CandlestickChart from './CandlestickChart';
import DomTrendChart from './DomTrendChart';
import styles from './MarketMonitorPanel.module.css';

interface MarketMonitorPanelProps {
  symbols: SymbolInfo[];
  selectedSymbol: string;
  timeframes: TimeframeOption[];
  selectedTimeframe: string;
  bars: MarketBar[];
  ticker: MarketTickerSnapshot | null;
  availability: MarketAvailability | null;
  depth: DepthSnapshot;
  fallbackMode: MarketFallbackMode | null;
  monitorActive: boolean;
  domSeries: DomTrendPoint[];
  signals: DomSignal[];
  selectedDuration: string;
  onSymbolChange: (symbol: string) => void;
  onTimeframeChange: (timeframe: string) => void;
  onToggleMonitor: () => void;
  onRefresh: () => void;
  onDurationChange: (duration: string) => void;
}

const DURATION_OPTIONS = [
  { value: '6H', label: '近 6 小时' },
  { value: '12H', label: '近 12 小时' },
  { value: '1D', label: '近 1 天' },
  { value: '3D', label: '近 3 天' }
];

const formatNumber = (value: number | null | undefined, fractionDigits = 2): string => {
  if (value === null || value === undefined || Number.isNaN(value)) {
    return '—';
  }
  return value.toFixed(fractionDigits);
};

const formatPercent = (value: number | null | undefined): string => {
  if (value === null || value === undefined || Number.isNaN(value)) {
    return '—';
  }
  const sign = value > 0 ? '+' : '';
  return `${sign}${value.toFixed(2)}%`;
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

function MarketMonitorPanel({
  symbols,
  selectedSymbol,
  timeframes,
  selectedTimeframe,
  bars,
  ticker,
  availability,
  depth,
  fallbackMode,
  monitorActive,
  domSeries,
  signals,
  selectedDuration,
  onSymbolChange,
  onTimeframeChange,
  onToggleMonitor,
  onRefresh,
  onDurationChange
}: MarketMonitorPanelProps) {

  const latestBar = bars.length > 0 ? bars[bars.length - 1] : undefined;
  const previousBar = bars.length > 1 ? bars[bars.length - 2] : undefined;
  const lastPrice = ticker?.last ?? latestBar?.close ?? null;
  const referencePrice = ticker?.close ?? previousBar?.close ?? latestBar?.open ?? null;
  const changeValue =
    ticker?.change ?? (lastPrice !== null && referencePrice !== null ? lastPrice - referencePrice : null);
  const changePercent =
    ticker?.changePercent ?? (changeValue !== null && referencePrice ? (changeValue / referencePrice) * 100 : null);
  const spread =
    ticker?.spread ??
    (ticker?.ask != null && ticker?.bid != null
      ? ticker.ask - ticker.bid
      : latestBar
        ? latestBar.high - latestBar.low
        : null);

  const metrics = useMemo(
    () => [
      { label: '最新价', value: formatNumber(lastPrice), className: '' },
      {
        label: '涨跌幅',
        value: formatPercent(changePercent),
        className: changePercent && changePercent >= 0 ? styles.metricPositive : styles.metricNegative
      },
      {
        label: '买一 / 卖一',
        value: `${formatNumber(ticker?.bid)} / ${formatNumber(ticker?.ask)}`,
        className: ''
      },
      { label: '价差', value: formatNumber(spread), className: '' },
      { label: '成交量', value: formatVolume(latestBar?.volume ?? ticker?.lastSize ?? null), className: '' },
      { label: '更新时间', value: depth.updatedAt ? new Date(depth.updatedAt).toLocaleTimeString() : '—', className: '' }
    ],
    [changePercent, depth.updatedAt, lastPrice, latestBar?.volume, spread, ticker?.ask, ticker?.bid, ticker?.lastSize]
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

  return (
    <section className={styles.panel}>
      <div className={styles.toolbar}>
        <div className={styles.toolbarLeft}>
          <select
            className={styles.symbolSelect}
            value={selectedSymbol}
            onChange={(event) => onSymbolChange(event.target.value)}
          >
            {symbols.map((symbol) => (
              <option key={symbol.symbol} value={symbol.symbol}>
                {symbol.symbol} · {symbol.description}
              </option>
            ))}
          </select>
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
          >
            <span className={styles.monitorIndicator} aria-hidden="true" />
            {monitorActive ? '监控中' : '监控'}
          </button>
        </div>
      </div>
      <div className={styles.body}>
        {!monitorActive ? (
          <div className={styles.monitorPaused}>
            当前监控已暂停，点击“监控”按钮将重新请求 DOM 指标与 K 线数据并恢复实时订阅。
          </div>
        ) : null}
        <div className={styles.metrics}>
          {metrics.map((metric) => (
            <div key={metric.label} className={styles.metric}>
              <span className={styles.metricLabel}>{metric.label}</span>
              <span className={`${styles.metricValue} ${metric.className}`.trim()}>{metric.value}</span>
            </div>
          ))}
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
            <span>{fallbackMode === 'http-polling' ? '实时性降低：已切换为 HTTP 轮询' : '实时模式：WebSocket'}</span>
          </div>
          <CandlestickChart bars={bars} />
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
              <span className={styles.footerValue}>{formatVolume(latestBar?.volume ?? null)}</span>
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
