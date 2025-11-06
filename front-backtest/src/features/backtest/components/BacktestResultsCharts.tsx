import { useMemo } from 'react';
import styles from './BacktestDashboard.module.css';
import type {
  BacktestEquityPoint,
  BacktestMetricAggregate,
  BacktestMetricPoint
} from '../types';

export interface BacktestResultsChartsProps {
  equityCurve: BacktestEquityPoint[];
  metrics: BacktestMetricPoint[];
  aggregates: BacktestMetricAggregate[];
}

interface LinePoint {
  x: number;
  y: number;
}

const WIDTH = 480;
const HEIGHT = 220;

const COLORS = ['#38bdf8', '#34d399', '#fbbf24', '#f472b6', '#a855f7'];

const formatNumber = (value: number): string =>
  new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 2 }).format(value);

const isPercentMetric = (metric: string): boolean => {
  const key = metric.toLowerCase();
  return (
    key.includes('rate') ||
    key.includes('ratio') ||
    key.includes('收益率') ||
    key.includes('胜率') ||
    key.includes('回撤')
  );
};

const formatMetricValue = (metric: string, value: number | null | undefined): string => {
  if (value == null || !Number.isFinite(value)) {
    return '—';
  }
  if (isPercentMetric(metric)) {
    const ratio = Math.abs(value) <= 1 ? value * 100 : value;
    return `${formatNumber(ratio)}%`;
  }
  return formatNumber(value);
};

const buildPath = (points: LinePoint[]): string => {
  if (!points.length) {
    return '';
  }
  const [first, ...rest] = points;
  let d = `M ${first.x} ${first.y}`;
  for (const point of rest) {
    d += ` L ${point.x} ${point.y}`;
  }
  return d;
};

const normalizeSeries = (values: number[]): ((value: number, index: number, length: number) => LinePoint) => {
  if (!values.length) {
    return () => ({ x: 0, y: HEIGHT });
  }
  const min = Math.min(...values);
  const max = Math.max(...values);
  const range = max - min || 1;
  return (value, index, length) => {
    const x = length > 1 ? (index / (length - 1)) * WIDTH : WIDTH / 2;
    const y = HEIGHT - ((value - min) / range) * HEIGHT;
    return { x, y };
  };
};

const collectMetricSeries = (metrics: BacktestMetricPoint[]) => {
  if (!metrics.length) {
    return [] as Array<{ metric: string; points: BacktestMetricPoint[] }>;
  }
  const seriesMap = new Map<string, BacktestMetricPoint[]>();
  for (const point of metrics) {
    const list = seriesMap.get(point.metric) ?? [];
    list.push(point);
    seriesMap.set(point.metric, list);
  }
  const series = Array.from(seriesMap.entries()).map(([metric, points]) => ({
    metric,
    points: points.sort(
      (a, b) => new Date(a.timestamp).getTime() - new Date(b.timestamp).getTime()
    )
  }));
  return series.filter((entry) => entry.points.length > 1);
};

export function BacktestResultsCharts({
  equityCurve,
  metrics,
  aggregates
}: BacktestResultsChartsProps) {
  const equityChart = useMemo(() => {
    if (!equityCurve.length) {
      return null;
    }
    const sorted = [...equityCurve].sort(
      (a, b) => new Date(a.timestamp).getTime() - new Date(b.timestamp).getTime()
    );
    const values = sorted.map((point) => point.value);
    const normalizer = normalizeSeries(values);
    const points = sorted.map((point, index) => normalizer(point.value, index, sorted.length));
    const path = buildPath(points);
    const gradientStops = [points[0], points[points.length - 1]];
    const startValue = values[0];
    const endValue = values[values.length - 1];
    const change = endValue - startValue;
    const changePercent = startValue ? (change / startValue) * 100 : 0;
    return { path, points, startValue, endValue, change, changePercent, gradientStops };
  }, [equityCurve]);

  const metricSeries = useMemo(() => {
    const series = collectMetricSeries(metrics);
    if (!series.length) {
      return [] as Array<{
        metric: string;
        path: string;
        color: string;
        latest: BacktestMetricPoint;
        first: BacktestMetricPoint;
      }>;
    }
    const selected = series.slice(0, COLORS.length);
    const allValues = selected.flatMap((entry) => entry.points.map((point) => point.value));
    const normalizer = normalizeSeries(allValues);
    return selected.map((entry, index) => {
      const points = entry.points.map((point, pointIndex) =>
        normalizer(point.value, pointIndex, entry.points.length)
      );
      return {
        metric: entry.metric,
        path: buildPath(points),
        color: COLORS[index % COLORS.length],
        latest: entry.points[entry.points.length - 1],
        first: entry.points[0]
      };
    });
  }, [metrics]);

  const aggregateLookup = useMemo(() => {
    const map = new Map<string, BacktestMetricAggregate>();
    for (const aggregate of aggregates) {
      map.set(aggregate.metric, aggregate);
    }
    return map;
  }, [aggregates]);

  return (
    <section className={styles.resultsCharts} data-testid="backtest-results-charts">
      <div className={styles.chartCard}>
        <header className={styles.chartCardHeader}>
          <h3>收益曲线</h3>
          {equityChart ? (
            <div className={styles.chartSummaryMeta}>
              <span>
                起始：<strong>{formatNumber(equityChart.startValue)}</strong>
              </span>
              <span>
                结束：<strong>{formatNumber(equityChart.endValue)}</strong>
              </span>
              <span>
                变化：<strong>{formatNumber(equityChart.change)}</strong>
                <small className={equityChart.change >= 0 ? styles.valuePositive : styles.valueNegative}>
                  （{formatNumber(equityChart.changePercent)}%）
                </small>
              </span>
            </div>
          ) : null}
        </header>
        <div className={styles.resultsChartBody}>
          {equityChart ? (
            <svg
              viewBox={`0 0 ${WIDTH} ${HEIGHT}`}
              role="img"
              aria-label="回测收益曲线"
              className={styles.resultsChartSvg}
            >
              <defs>
                <linearGradient id="equityGradient" x1="0" y1="0" x2="0" y2="1">
                  <stop offset="0%" stopColor="rgba(56, 189, 248, 0.55)" />
                  <stop offset="100%" stopColor="rgba(56, 189, 248, 0.05)" />
                </linearGradient>
              </defs>
              <path d={equityChart.path} fill="none" stroke="#38bdf8" strokeWidth={3} />
              <path
                d={`${equityChart.path} L ${WIDTH} ${HEIGHT} L 0 ${HEIGHT} Z`}
                fill="url(#equityGradient)"
                stroke="none"
                opacity={0.7}
              />
            </svg>
          ) : (
            <p className={styles.metricHint}>暂无收益曲线数据。</p>
          )}
        </div>
      </div>
      <div className={styles.chartCard}>
        <header className={styles.chartCardHeader}>
          <h3>指标对比</h3>
          <span className={styles.chartHint}>展示最多 {COLORS.length} 条指标的时间序列走势</span>
        </header>
        <div className={styles.resultsChartBody}>
          {metricSeries.length ? (
            <svg
              viewBox={`0 0 ${WIDTH} ${HEIGHT}`}
              role="img"
              aria-label="回测指标对比"
              className={styles.resultsChartSvg}
            >
              {metricSeries.map((series) => (
                <path
                  key={series.metric}
                  d={series.path}
                  fill="none"
                  stroke={series.color}
                  strokeWidth={2}
                  strokeLinejoin="round"
                  strokeLinecap="round"
                />
              ))}
            </svg>
          ) : (
            <p className={styles.metricHint}>暂无足够的指标时间序列用于绘制。</p>
          )}
        </div>
        {metricSeries.length ? (
          <ul className={styles.chartLegend}>
            {metricSeries.map((series) => {
              const aggregate = aggregateLookup.get(series.metric);
              const latestValue = aggregate?.latest?.value ?? series.latest.value;
              const change = series.latest.value - series.first.value;
              return (
                <li key={series.metric}>
                  <span className={styles.legendDot} style={{ background: series.color }} />
                  <div>
                    <strong>{series.metric}</strong>
                    <small>
                      当前：{formatMetricValue(series.metric, latestValue)} · 变化：
                      {formatMetricValue(series.metric, change)}
                    </small>
                  </div>
                </li>
              );
            })}
          </ul>
        ) : null}
      </div>
    </section>
  );
}

export default BacktestResultsCharts;
