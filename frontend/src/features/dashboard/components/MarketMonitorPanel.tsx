import { useMemo } from 'react';
import type {
  DepthSnapshot,
  MarketAvailability,
  MarketBar,
  MarketFallbackMode,
  MarketTickerSnapshot,
  SymbolInfo,
  TimeframeOption
} from '../types';
import CandlestickChart from './CandlestickChart';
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
  onSymbolChange: (symbol: string) => void;
  onTimeframeChange: (timeframe: string) => void;
  onToggleMonitor: () => void;
  onRefresh: () => void;
}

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
  const start = value.start ? new Date(value.start).toLocaleString() : '—';
  const end = value.end ? new Date(value.end).toLocaleString() : '—';
  return `覆盖区间：${start} ~ ${end} · 文件 ${value.fileCount ?? 0} 个`;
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
  onSymbolChange,
  onTimeframeChange,
  onToggleMonitor,
  onRefresh
}: MarketMonitorPanelProps) {
  const latestBar = bars.length > 0 ? bars[bars.length - 1] : undefined;
  const previousBar = bars.length > 1 ? bars[bars.length - 2] : undefined;
  const lastPrice = ticker?.last ?? latestBar?.close ?? null;
  const referencePrice = ticker?.close ?? previousBar?.close ?? latestBar?.open ?? null;
  const changeValue =
    ticker?.change ?? (lastPrice !== null && referencePrice !== null ? lastPrice - referencePrice : null);
  const changePercent =
    ticker?.changePercent ?? (changeValue !== null && referencePrice ? (changeValue / referencePrice) * 100 : null);
  const spread = ticker?.spread ??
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

  const bids = depth.bids.slice(0, 6);
  const asks = depth.asks.slice(0, 6);

  return (
    <section className={styles.panel}>
      <div className={styles.header}>
        <div className={styles.headerLeft}>
          <select
            className={styles.select}
            value={selectedSymbol}
            onChange={(event) => onSymbolChange(event.target.value)}
          >
            {symbols.map((symbol) => (
              <option key={symbol.symbol} value={symbol.symbol}>
                {symbol.symbol} · {symbol.description}
              </option>
            ))}
          </select>
          <div className={styles.timeframes}>
            {timeframes.map((timeframe) => (
              <button
                key={timeframe.value}
                type="button"
                className={`${styles.timeframeButton} ${
                  timeframe.value === selectedTimeframe ? styles.timeframeActive : ''
                }`.trim()}
                onClick={() => onTimeframeChange(timeframe.value)}
              >
                {timeframe.label}
              </button>
            ))}
          </div>
        </div>
        <div className={styles.headerActions}>
          <button type="button" className={styles.headerButton} onClick={onRefresh}>
            刷新
          </button>
          <button
            type="button"
            className={`${styles.headerButton} ${styles.monitorButton} ${
              monitorActive ? styles.monitorButtonActive : styles.monitorButtonInactive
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
            当前监控已暂停，点击“监控”按钮将重新请求 DOM 与 K 线数据并恢复实时订阅。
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
        <div className={styles.chartArea}>
          <div className={styles.chartHeader}>
            <span>价格蜡烛图（含成交量）</span>
            <span>{fallbackMode === 'http-polling' ? '实时性降低：已切换为 HTTP 轮询' : '实时模式：WebSocket'}</span>
          </div>
          <CandlestickChart bars={bars} />
          <div className={styles.availability}>{formatTimeRange(availability)}</div>
        </div>
        <div className={styles.orderBook}>
          <div className={styles.orderSide}>
            <div className={styles.orderTitle}>买盘 DOM</div>
            <table className={styles.orderTable}>
              <thead>
                <tr>
                  <th>价格</th>
                  <th>数量</th>
                </tr>
              </thead>
              <tbody>
                {bids.map((bid, index) => (
                  <tr key={`bid-${index}`}>
                    <td className={styles.bid}>{bid.price.toFixed(2)}</td>
                    <td>{bid.size.toLocaleString()}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className={styles.orderSide}>
            <div className={styles.orderTitle}>卖盘 DOM</div>
            <table className={styles.orderTable}>
              <thead>
                <tr>
                  <th>价格</th>
                  <th>数量</th>
                </tr>
              </thead>
              <tbody>
                {asks.map((ask, index) => (
                  <tr key={`ask-${index}`}>
                    <td className={styles.ask}>{ask.price.toFixed(2)}</td>
                    <td>{ask.size.toLocaleString()}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      </div>
    </section>
  );
}

export default MarketMonitorPanel;
