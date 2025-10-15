import { useMemo, useRef } from 'react';
import type { PointerEvent as ReactPointerEvent } from 'react';
import type { MarketBar } from '../types';
import styles from './ChartArea.module.css';

export interface PriceOverlay {
  id: string;
  price: number;
  label: string;
  color: string;
  dashed?: boolean;
  draggable?: boolean;
  onDrag?: (price: number) => void;
}

interface CandlestickChartProps {
  bars: MarketBar[];
  height?: number;
  overlays?: PriceOverlay[];
}

const mapRange = (value: number, minValue: number, maxValue: number, size: number): number => {
  if (maxValue === minValue) {
    return size / 2;
  }
  return ((maxValue - value) / (maxValue - minValue)) * size;
};

const clamp = (value: number, min: number, max: number): number => {
  return Math.min(Math.max(value, min), max);
};

const PRICE_AREA_PADDING = 8;
const SKELETON_COLUMN_COUNT = 8;

function CandlestickChart({ bars, height = 320, overlays = [] }: CandlestickChartProps) {
  const svgRef = useRef<SVGSVGElement | null>(null);
  const data = useMemo(() => {
    if (!Array.isArray(bars) || bars.length === 0) {
      return [] as MarketBar[];
    }
    return bars;
  }, [bars]);

  if (data.length === 0) {
    return (
      <div className={styles.emptyPlaceholder} aria-live="polite">
        暂无 K 线数据，等待历史查询返回结果。
      </div>
    );
  }

  if (data.length < 2) {
    const placeholderCount = Math.max(4, Math.min(SKELETON_COLUMN_COUNT, data.length + 3));
    return (
      <div className={styles.loadingState} role="status" aria-live="polite" aria-busy="true">
        <p>等待首个行情推送…</p>
        <div className={styles.loadingSkeleton} aria-hidden="true">
          {Array.from({ length: placeholderCount }).map((_, index) => (
            <span key={index} />
          ))}
        </div>
      </div>
    );
  }

  const priceHeight = height * 0.7;
  const volumeHeight = height * 0.3;
  const gap = 4;
  const baseWidth = Math.max(360, data.length * 14 + gap * 2);
  const candleWidth = Math.max(6, Math.min(16, Math.floor((baseWidth - gap * (data.length + 1)) / data.length)));
  const chartWidth = Math.max(data.length * (candleWidth + gap) + gap, baseWidth);
  const prices = data
    .flatMap((bar) => [bar.high ?? null, bar.low ?? null])
    .filter((value): value is number => typeof value === 'number' && Number.isFinite(value));
  const overlayPrices = overlays
    .map((overlay) => overlay.price)
    .filter((value): value is number => typeof value === 'number' && Number.isFinite(value));
  const combined = [...prices, ...overlayPrices];
  const maxPrice = combined.length ? Math.max(...combined) : Math.max(...prices);
  const minPrice = combined.length ? Math.min(...combined) : Math.min(...prices);
  const maxVolume = Math.max(...data.map((bar) => bar.volume ?? 0));

  const effectiveMax = maxPrice === minPrice ? maxPrice + 1 : maxPrice;
  const effectiveMin = maxPrice === minPrice ? minPrice - 1 : minPrice;

  const yForPrice = (value: number) => mapRange(value, effectiveMin, effectiveMax, priceHeight) + PRICE_AREA_PADDING;
  const priceForY = (value: number) => {
    const ratio = clamp(value, 0, priceHeight) / priceHeight;
    return effectiveMax - (effectiveMax - effectiveMin) * ratio;
  };

  const handlePointerDown = (overlay: PriceOverlay) => (event: ReactPointerEvent<SVGLineElement | SVGCircleElement>) => {
    if (!overlay.draggable || !overlay.onDrag) {
      return;
    }
    event.preventDefault();
    const svg = svgRef.current;
    if (!svg) {
      return;
    }

    const updateFromClientY = (clientY: number) => {
      const rect = svg.getBoundingClientRect();
      const relativeY = clientY - rect.top - PRICE_AREA_PADDING;
      const nextPrice = priceForY(relativeY);
      overlay.onDrag?.(nextPrice);
    };

    updateFromClientY(event.clientY);

    const handleMove = (moveEvent: PointerEvent) => {
      moveEvent.preventDefault();
      updateFromClientY(moveEvent.clientY);
    };

    const handleUp = () => {
      window.removeEventListener('pointermove', handleMove);
      window.removeEventListener('pointerup', handleUp);
    };

    window.addEventListener('pointermove', handleMove);
    window.addEventListener('pointerup', handleUp);
  };

  return (
    <svg
      ref={svgRef}
      width="100%"
      viewBox={`0 0 ${chartWidth} ${height}`}
      preserveAspectRatio="none"
      role="img"
      aria-label="K线图"
    >
      {data.map((bar, index) => {
        const x = index * (candleWidth + gap) + gap;
        const open = bar.open ?? bar.close ?? 0;
        const close = bar.close ?? bar.open ?? 0;
        const high = bar.high ?? Math.max(open, close);
        const low = bar.low ?? Math.min(open, close);
        const yHigh = mapRange(high, effectiveMin, effectiveMax, priceHeight);
        const yLow = mapRange(low, effectiveMin, effectiveMax, priceHeight);
        const yOpen = mapRange(open, effectiveMin, effectiveMax, priceHeight);
        const yClose = mapRange(close, effectiveMin, effectiveMax, priceHeight);
        const positive = close >= open;
        const volume = bar.volume ?? 0;
        const volumeHeightScaled = maxVolume > 0 ? (volume / maxVolume) * (volumeHeight - 12) : 0;
        return (
          <g key={bar.timestamp ?? index}>
            <line
              x1={x + candleWidth / 2}
              x2={x + candleWidth / 2}
              y1={yHigh + PRICE_AREA_PADDING}
              y2={yLow + PRICE_AREA_PADDING}
              stroke={positive ? '#4ade80' : '#f87171'}
              strokeWidth={1.2}
            />
            <rect
              x={x}
              y={Math.min(yOpen, yClose) + PRICE_AREA_PADDING}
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
        y1={priceHeight + PRICE_AREA_PADDING + 6}
        y2={priceHeight + PRICE_AREA_PADDING + 6}
        stroke="rgba(148, 163, 184, 0.25)"
        strokeDasharray="6 6"
      />
      {(() => {
        const overlayEntries = overlays
          .filter((overlay) => Number.isFinite(overlay.price))
          .map((overlay) => {
            const y = yForPrice(overlay.price);
            return {
              overlay,
              y,
              labelLength: overlay.label?.length ?? 0
            };
          });

        const sortedByY = overlayEntries.slice().sort((a, b) => a.y - b.y);
        const MIN_VERTICAL_GAP = 18;
        const LONG_LABEL_THRESHOLD = 12;
        let lastY: number | null = null;
        let lastPlacement: 'above' | 'below' = 'below';
        const placementMap = new Map<string, { y: number; placement: 'above' | 'below' }>();

        for (const entry of sortedByY) {
          const isCluster = lastY !== null && Math.abs(entry.y - lastY) < MIN_VERTICAL_GAP;
          const shouldAlternate = isCluster || entry.labelLength >= LONG_LABEL_THRESHOLD;
          const placement: 'above' | 'below' = shouldAlternate
            ? lastPlacement === 'above'
              ? 'below'
              : 'above'
            : 'above';

          placementMap.set(entry.overlay.id, { y: entry.y, placement });
          lastY = entry.y;
          lastPlacement = placement;
        }

        return overlayEntries.map(({ overlay }) => {
          const layout = placementMap.get(overlay.id);
          if (!layout) {
            return null;
          }
          const textY = layout.placement === 'above' ? layout.y - 6 : layout.y + 14;
          return (
            <g key={overlay.id}>
              <line
                x1={0}
                x2={chartWidth}
                y1={layout.y}
                y2={layout.y}
                stroke={overlay.color}
                strokeWidth={1.6}
                strokeDasharray={overlay.dashed ? '6 6' : undefined}
                opacity={overlay.dashed ? 0.85 : 1}
                cursor={overlay.draggable ? 'ns-resize' : 'default'}
                onPointerDown={handlePointerDown(overlay)}
              />
              <text
                x={chartWidth - 8}
                y={textY}
                textAnchor="end"
                fontSize={11}
                fill={overlay.color}
                fontWeight={600}
                dominantBaseline={layout.placement === 'above' ? 'alphabetic' : 'hanging'}
              >
                {overlay.label}
              </text>
              {overlay.draggable ? (
                <circle
                  cx={chartWidth - 12}
                  cy={layout.y}
                  r={5.5}
                  fill={overlay.color}
                  opacity={0.85}
                  onPointerDown={handlePointerDown(overlay)}
                />
              ) : null}
            </g>
          );
        });
      })()}
    </svg>
  );
}

export default CandlestickChart;
