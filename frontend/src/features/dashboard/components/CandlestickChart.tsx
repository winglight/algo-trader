import { useMemo } from 'react';
import type { MarketBar } from '../types';
import styles from './ChartArea.module.css';

interface CandlestickChartProps {
  bars: MarketBar[];
  height?: number;
}

const mapRange = (value: number, minValue: number, maxValue: number, size: number): number => {
  if (maxValue === minValue) {
    return size / 2;
  }
  return ((maxValue - value) / (maxValue - minValue)) * size;
};

function CandlestickChart({ bars, height = 320 }: CandlestickChartProps) {
  const data = useMemo(() => {
    if (!Array.isArray(bars) || bars.length === 0) {
      return [] as MarketBar[];
    }
    return bars.slice(-80);
  }, [bars]);

  if (data.length === 0) {
    return <div className={styles.emptyPlaceholder}>暂无 K 线数据，等待历史查询返回结果。</div>;
  }

  const priceHeight = height * 0.7;
  const volumeHeight = height * 0.3;
  const gap = 4;
  const candleWidth = Math.max(6, Math.min(16, Math.floor((800 - gap * data.length) / data.length)));
  const chartWidth = data.length * (candleWidth + gap) + gap;
  const maxPrice = Math.max(...data.map((bar) => bar.high ?? 0));
  const minPrice = Math.min(...data.map((bar) => bar.low ?? 0));
  const maxVolume = Math.max(...data.map((bar) => bar.volume ?? 0));

  return (
    <svg width="100%" viewBox={`0 0 ${chartWidth} ${height}`} preserveAspectRatio="none" role="img" aria-label="K线图">
      {data.map((bar, index) => {
        const x = index * (candleWidth + gap) + gap;
        const open = bar.open ?? bar.close ?? 0;
        const close = bar.close ?? bar.open ?? 0;
        const high = bar.high ?? Math.max(open, close);
        const low = bar.low ?? Math.min(open, close);
        const yHigh = mapRange(high, minPrice, maxPrice, priceHeight);
        const yLow = mapRange(low, minPrice, maxPrice, priceHeight);
        const yOpen = mapRange(open, minPrice, maxPrice, priceHeight);
        const yClose = mapRange(close, minPrice, maxPrice, priceHeight);
        const positive = close >= open;
        const volume = bar.volume ?? 0;
        const volumeHeightScaled = maxVolume > 0 ? (volume / maxVolume) * (volumeHeight - 12) : 0;
        return (
          <g key={bar.timestamp ?? index}>
            <line
              x1={x + candleWidth / 2}
              x2={x + candleWidth / 2}
              y1={yHigh + 8}
              y2={yLow + 8}
              stroke={positive ? '#4ade80' : '#f87171'}
              strokeWidth={1.2}
            />
            <rect
              x={x}
              y={Math.min(yOpen, yClose) + 8}
              width={candleWidth}
              height={Math.max(Math.abs(yClose - yOpen), 2)}
              fill={positive ? 'rgba(74, 222, 128, 0.8)' : 'rgba(248, 113, 113, 0.8)'}
              stroke={positive ? '#16a34a' : '#dc2626'}
              strokeWidth={0.8}
              rx={1.6}
            />
            <rect
              x={x}
              y={priceHeight + 20 + (volumeHeight - volumeHeightScaled)}
              width={candleWidth}
              height={Math.max(volumeHeightScaled, 1.5)}
              fill={positive ? 'rgba(59, 130, 246, 0.45)' : 'rgba(236, 72, 153, 0.4)'}
            />
          </g>
        );
      })}
      <line
        x1={0}
        x2={chartWidth}
        y1={priceHeight + 14}
        y2={priceHeight + 14}
        stroke="rgba(148, 163, 184, 0.25)"
        strokeDasharray="6 6"
      />
    </svg>
  );
}

export default CandlestickChart;
