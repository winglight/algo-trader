import PanelCard from './PanelCard';
import styles from './ChartArea.module.css';

interface ChartAreaProps {
  symbol: string;
  timeframe: string;
}

function ChartArea({ symbol, timeframe }: ChartAreaProps) {
  return (
    <PanelCard
      title="行情图表"
      subtitle={`标的 ${symbol} · 周期 ${timeframe}`}
      actions={[{ label: '加载更多历史' }, { label: '指标设置' }]}
    >
      <div className={styles.container}>
        <div className={styles.chartPlaceholder}>
          图表组件预留区（后续接入 TradingView / lightweight-charts）
        </div>
        <div className={styles.metricsRow}>
          <div className={styles.metric}>
            <span className={styles.metricLabel}>最新价</span>
            <span className={styles.metricValue}>175.40</span>
          </div>
          <div className={styles.metric}>
            <span className={styles.metricLabel}>涨跌幅</span>
            <span className={styles.metricValue}>+1.35%</span>
          </div>
          <div className={styles.metric}>
            <span className={styles.metricLabel}>成交量</span>
            <span className={styles.metricValue}>1.2M</span>
          </div>
          <div className={styles.metric}>
            <span className={styles.metricLabel}>波动率(5日)</span>
            <span className={styles.metricValue}>1.82%</span>
          </div>
        </div>
      </div>
    </PanelCard>
  );
}

export default ChartArea;
