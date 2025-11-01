import styles from './BacktestDashboard.module.css';
import type { BacktestEquityPoint, BacktestRunStatus } from '../types';

export interface BacktestChartProps {
  equityCurve: BacktestEquityPoint[];
  status: BacktestRunStatus | null;
}

const formatValue = (value: number): string =>
  new Intl.NumberFormat('zh-CN', { style: 'currency', currency: 'CNY' }).format(value);

export function BacktestChart({ equityCurve, status }: BacktestChartProps) {
  if (!equityCurve.length) {
    return (
      <div className={styles.chartPanel} data-testid="backtest-chart-empty">
        <h2>权益曲线</h2>
        <p>尚无回测数据，请选择或启动回测。</p>
      </div>
    );
  }

  const start = equityCurve[0];
  const end = equityCurve[equityCurve.length - 1];
  const change = end.value - start.value;
  const changePct = start.value ? (change / start.value) * 100 : 0;

  return (
    <div className={styles.chartPanel} data-testid="backtest-chart">
      <h2>权益曲线</h2>
      <p>
        当前状态：<strong>{status ?? '未知'}</strong>
      </p>
      <p>
        初始权益：<strong>{formatValue(start.value)}</strong>
      </p>
      <p>
        最新权益：<strong>{formatValue(end.value)}</strong>
      </p>
      <p>
        累计收益：<strong>{formatValue(change)}</strong> ({changePct.toFixed(2)}%)
      </p>
      <div role="presentation" aria-hidden>
        <pre>{JSON.stringify(equityCurve.slice(-20), null, 2)}</pre>
      </div>
    </div>
  );
}

export default BacktestChart;
