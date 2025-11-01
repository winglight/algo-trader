import styles from './BacktestDashboard.module.css';
import type { BacktestMetricPoint } from '../types';

export interface BacktestMetricsProps {
  metrics: BacktestMetricPoint[];
}

const formatNumber = (value: number): string =>
  new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 2 }).format(value);

export function BacktestMetrics({ metrics }: BacktestMetricsProps) {
  if (!metrics.length) {
    return (
      <div className={styles.row} data-testid="backtest-metrics-empty">
        <div>
          <h3>回测指标</h3>
          <p>暂无指标数据。</p>
        </div>
      </div>
    );
  }

  const latestByMetric = new Map<string, BacktestMetricPoint>();
  for (const point of metrics) {
    const prev = latestByMetric.get(point.metric);
    if (!prev || new Date(point.timestamp) > new Date(prev.timestamp)) {
      latestByMetric.set(point.metric, point);
    }
  }

  return (
    <div className={`${styles.row} ${styles.metrics}`} data-testid="backtest-metrics">
      {[...latestByMetric.entries()].map(([metric, point]) => (
        <div key={metric}>
          <h4>{metric}</h4>
          <p>{formatNumber(point.value)}</p>
          <small>{new Date(point.timestamp).toLocaleString('zh-CN')}</small>
        </div>
      ))}
    </div>
  );
}

export default BacktestMetrics;
