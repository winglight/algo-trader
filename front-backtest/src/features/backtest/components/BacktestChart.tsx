import { useEffect, useMemo, useRef } from 'react';
import {
  CrosshairMode,
  createChart,
  type CandlestickData,
  type IChartApi,
  type ISeriesApi,
  type LineData,
  type MouseEventParams,
  type UTCTimestamp
} from 'lightweight-charts';
import styles from './BacktestDashboard.module.css';
import type {
  BacktestEquityPoint,
  BacktestPlaybackMode,
  BacktestPlaybackStatus,
  BacktestPriceBar,
  BacktestRunStatus,
  BacktestStreamState
} from '../types';

export interface BacktestChartProps {
  priceBars: BacktestPriceBar[];
  equityCurve: BacktestEquityPoint[];
  status: BacktestRunStatus | null;
  playbackMode: BacktestPlaybackMode;
  playbackStatus: BacktestPlaybackStatus;
  activeTimestamp: string | null;
  streamStatus: BacktestStreamState['status'];
  hasPlayback: boolean;
  isLoading?: boolean;
  error?: string | null;
  onSeek?: (timestamp: string) => void;
}

const RUN_STATUS_LABELS: Record<BacktestRunStatus, string> = {
  pending: '排队',
  running: '运行中',
  paused: '已暂停',
  completed: '已完成',
  failed: '失败',
  cancelled: '已取消'
};

const STREAM_STATUS_LABELS: Record<BacktestStreamState['status'], string> = {
  idle: '未连接',
  connecting: '连接中',
  connected: '已连接',
  disconnected: '已断开'
};

const PLAYBACK_STATUS_LABELS: Record<BacktestPlaybackStatus, string> = {
  idle: '实时',
  loading: '加载中',
  ready: '待播放',
  playing: '播放中',
  paused: '已暂停',
  ended: '已结束'
};

const toUtcTimestamp = (value: string): UTCTimestamp | null => {
  const parsed = Date.parse(value);
  if (!Number.isFinite(parsed)) {
    return null;
  }
  return Math.floor(parsed / 1000) as UTCTimestamp;
};

export function BacktestChart({
  priceBars,
  equityCurve,
  status,
  playbackMode,
  playbackStatus,
  activeTimestamp,
  streamStatus,
  hasPlayback,
  isLoading = false,
  error,
  onSeek
}: BacktestChartProps) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const candlestickSeriesRef = useRef<ISeriesApi<'Candlestick'> | null>(null);
  const equitySeriesRef = useRef<ISeriesApi<'Area'> | null>(null);
  const resizeObserverRef = useRef<ResizeObserver | null>(null);

  const candlestickData = useMemo(() => {
    return priceBars
      .map((bar) => {
        const time = toUtcTimestamp(bar.timestamp);
        if (!time) {
          return null;
        }
        return {
          time,
          open: bar.open,
          high: bar.high,
          low: bar.low,
          close: bar.close
        } satisfies CandlestickData;
      })
      .filter((value): value is CandlestickData => value !== null);
  }, [priceBars]);

  const equityData = useMemo(() => {
    return equityCurve
      .map((point) => {
        const time = toUtcTimestamp(point.timestamp);
        if (!time) {
          return null;
        }
        return {
          time,
          value: point.value
        } satisfies LineData;
      })
      .filter((value): value is LineData => value !== null);
  }, [equityCurve]);

  useEffect(() => {
    const container = containerRef.current;
    if (!container) {
      return;
    }
    const chart = createChart(container, {
      autoSize: true,
      layout: {
        background: { color: 'transparent' },
        textColor: '#e2e8f0',
        fontSize: 12
      },
      rightPriceScale: {
        visible: true,
        borderVisible: false,
        scaleMargins: {
          top: 0.05,
          bottom: 0.6
        }
      },
      leftPriceScale: {
        visible: true,
        borderVisible: false,
        scaleMargins: {
          top: 0.7,
          bottom: 0.05
        }
      },
      crosshair: {
        mode: CrosshairMode.Normal,
        vertLine: {
          color: 'rgba(148, 163, 184, 0.5)',
          width: 1,
          style: 1
        },
        horzLine: {
          color: 'rgba(148, 163, 184, 0.5)',
          width: 1,
          style: 1
        }
      },
      timeScale: {
        borderVisible: false,
        timeVisible: true,
        secondsVisible: false
      },
      grid: {
        vertLines: {
          color: 'rgba(148, 163, 184, 0.16)'
        },
        horzLines: {
          color: 'rgba(148, 163, 184, 0.12)'
        }
      }
    });

    const candlestickSeries = chart.addCandlestickSeries({
      upColor: '#22c55e',
      downColor: '#ef4444',
      borderVisible: false,
      wickUpColor: '#22c55e',
      wickDownColor: '#ef4444'
    });
    const areaSeries = chart.addAreaSeries({
      priceScaleId: 'left',
      lineColor: '#38bdf8',
      topColor: 'rgba(56, 189, 248, 0.35)',
      bottomColor: 'rgba(56, 189, 248, 0.05)',
      lineWidth: 2
    });

    candlestickSeriesRef.current = candlestickSeries;
    equitySeriesRef.current = areaSeries;
    chartRef.current = chart;

    if (typeof ResizeObserver !== 'undefined') {
      const observer = new ResizeObserver((entries) => {
        for (const entry of entries) {
          const { width, height } = entry.contentRect;
          chart.applyOptions({ width, height });
        }
      });
      observer.observe(container);
      resizeObserverRef.current = observer;
    }

    return () => {
      resizeObserverRef.current?.disconnect();
      resizeObserverRef.current = null;
      chart.remove();
      chartRef.current = null;
      candlestickSeriesRef.current = null;
      equitySeriesRef.current = null;
    };
  }, []);

  useEffect(() => {
    const series = candlestickSeriesRef.current;
    const chart = chartRef.current;
    if (!series) {
      return;
    }
    series.setData(candlestickData);
    if (chart && playbackMode === 'realtime' && candlestickData.length) {
      chart.timeScale().fitContent();
    }
  }, [candlestickData, playbackMode]);

  useEffect(() => {
    const series = equitySeriesRef.current;
    if (!series) {
      return;
    }
    series.setData(equityData);
  }, [equityData]);

  useEffect(() => {
    const series = candlestickSeriesRef.current;
    if (!series || playbackMode !== 'playback') {
      series?.setMarkers([]);
      return;
    }
    if (!activeTimestamp) {
      series.setMarkers([]);
      return;
    }
    const time = toUtcTimestamp(activeTimestamp);
    if (!time) {
      series.setMarkers([]);
      return;
    }
    series.setMarkers([
      {
        time,
        position: 'aboveBar',
        color: '#38bdf8',
        shape: 'circle'
      }
    ]);
  }, [activeTimestamp, playbackMode]);

  useEffect(() => {
    const chart = chartRef.current;
    if (!chart || !onSeek) {
      return;
    }
    const handler = (param: MouseEventParams) => {
      if (!param.time || typeof param.time !== 'number') {
        return;
      }
      const iso = new Date(param.time * 1000).toISOString();
      onSeek(iso);
    };
    chart.subscribeClick(handler);
    return () => {
      chart.unsubscribeClick(handler);
    };
  }, [onSeek]);

  const runStatusLabel = status ? RUN_STATUS_LABELS[status] ?? status : '未知';
  const streamLabel = STREAM_STATUS_LABELS[streamStatus] ?? streamStatus;
  const playbackLabel = PLAYBACK_STATUS_LABELS[playbackStatus] ?? playbackStatus;
  const formattedActiveTime = useMemo(() => {
    if (!activeTimestamp) {
      return null;
    }
    const parsed = Date.parse(activeTimestamp);
    if (!Number.isFinite(parsed)) {
      return null;
    }
    return new Date(parsed).toLocaleString('zh-CN');
  }, [activeTimestamp]);

  const hasData = candlestickData.length > 0 || equityData.length > 0;
  const primaryMessage = error
    ? `图表加载失败：${error}`
    : isLoading
    ? '图表数据加载中…'
    : !hasData
    ? '尚无可视化数据，等待回测或历史回放加载。'
    : null;

  const secondaryMessages: string[] = [];
  if (playbackMode === 'playback' && playbackStatus === 'ended') {
    secondaryMessages.push('回放已结束，可重新播放或返回实时模式。');
  }
  if (streamStatus === 'disconnected') {
    secondaryMessages.push('实时数据流已断开，系统将自动重连。');
  }

  return (
    <div className={styles.chartPanel} data-testid="backtest-chart">
      <div className={styles.chartHeader}>
        <div>
          <h2>行情与净值</h2>
          <div className={styles.chartMeta}>
            <span>
              运行状态：<strong>{runStatusLabel}</strong>
            </span>
            <span>
              数据流：<strong>{streamLabel}</strong>
            </span>
            <span>
              回放：<strong>{hasPlayback ? playbackLabel : '暂无历史数据'}</strong>
              {playbackMode === 'playback' && formattedActiveTime ? (
                <em className={styles.chartMetaTime}>（{formattedActiveTime}）</em>
              ) : null}
            </span>
          </div>
        </div>
        <div className={styles.chartSummary}>
          <span>
            K 线：<strong>{candlestickData.length}</strong>
          </span>
          <span>
            净值点：<strong>{equityData.length}</strong>
          </span>
        </div>
      </div>
      {secondaryMessages.length ? (
        <ul className={styles.chartNotices}>
          {secondaryMessages.map((message) => (
            <li key={message}>{message}</li>
          ))}
        </ul>
      ) : null}
      <div className={styles.chartBody}>
        <div ref={containerRef} className={styles.chartCanvas} aria-hidden="true" />
        {primaryMessage ? (
          <div className={styles.chartOverlay} role="status">
            <p>{primaryMessage}</p>
          </div>
        ) : null}
      </div>
    </div>
  );
}

export default BacktestChart;
