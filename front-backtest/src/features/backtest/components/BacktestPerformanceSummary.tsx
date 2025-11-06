import styles from './BacktestDashboard.module.css';
import type { BacktestPerformanceStats, BacktestRunStatus } from '../types';

export interface BacktestPerformanceSummaryProps {
  performance: BacktestPerformanceStats | null;
  runStatus?: BacktestRunStatus | null;
}

const formatNumber = (value: number): string =>
  new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 2 }).format(value);

const formatCurrency = (value: number | null): string => {
  if (value == null || !Number.isFinite(value)) {
    return '—';
  }
  return `${value >= 0 ? '+' : ''}${formatNumber(value)}`;
};

const formatPercent = (value: number | null): string => {
  if (value == null || !Number.isFinite(value)) {
    return '—';
  }
  const ratio = Math.abs(value) <= 1 ? value * 100 : value;
  const formatted = formatNumber(ratio);
  return `${ratio >= 0 ? '+' : ''}${formatted}%`;
};

const formatStatus = (status: BacktestRunStatus | null | undefined): string => {
  if (!status) {
    return '未知状态';
  }
  switch (status) {
    case 'completed':
      return '已完成';
    case 'failed':
      return '失败';
    case 'cancelled':
      return '已取消';
    case 'running':
      return '运行中';
    case 'paused':
      return '已暂停';
    case 'pending':
    default:
      return '排队中';
  }
};

export function BacktestPerformanceSummary({
  performance,
  runStatus
}: BacktestPerformanceSummaryProps) {
  if (!performance) {
    return (
      <section className={styles.performanceSummary} data-testid="backtest-performance-summary-empty">
        <header className={styles.performanceHeader}>
          <h3>绩效摘要</h3>
          <span className={styles.performanceStatus}>状态：{formatStatus(runStatus)}</span>
        </header>
        <p className={styles.metricHint}>暂无可用的绩效统计，请等待回测完成或加载历史数据。</p>
      </section>
    );
  }

  const {
    initialEquity,
    finalEquity,
    netProfit,
    totalReturn,
    maxDrawdown,
    winRate,
    tradeCount,
    sharpeRatio,
    profitFactor,
    lastUpdatedAt
  } = performance;

  const statusLabel = formatStatus(runStatus);
  const lastUpdatedLabel = lastUpdatedAt ? new Date(lastUpdatedAt).toLocaleString('zh-CN') : null;

  return (
    <section className={styles.performanceSummary} data-testid="backtest-performance-summary">
      <header className={styles.performanceHeader}>
        <h3>绩效摘要</h3>
        <div className={styles.performanceMeta}>
          <span>状态：{statusLabel}</span>
          {lastUpdatedLabel ? <span>更新于：{lastUpdatedLabel}</span> : null}
        </div>
      </header>
      <div className={styles.performanceGrid}>
        <div className={styles.performanceCard}>
          <h4>累计收益率</h4>
          <span className={netProfit != null && netProfit < 0 ? styles.valueNegative : styles.valuePositive}>
            {formatPercent(totalReturn)}
          </span>
          <small>净收益：{formatCurrency(netProfit)}</small>
          <small>
            初始资金：{formatCurrency(initialEquity ?? null)} · 收盘权益：{formatCurrency(finalEquity ?? null)}
          </small>
        </div>
        <div className={styles.performanceCard}>
          <h4>最大回撤</h4>
          <span className={styles.valueWarning}>{formatPercent(maxDrawdown ? -Math.abs(maxDrawdown) : maxDrawdown)}</span>
          <small>越低越好，建议关注风险控制。</small>
        </div>
        <div className={styles.performanceCard}>
          <h4>胜率</h4>
          <span className={styles.valuePrimary}>{formatPercent(winRate)}</span>
          <small>交易次数：{tradeCount != null ? formatNumber(tradeCount) : '—'}</small>
        </div>
        <div className={styles.performanceCard}>
          <h4>风险收益</h4>
          <span className={styles.valuePrimary}>
            夏普：{sharpeRatio != null ? formatNumber(sharpeRatio) : '—'}
          </span>
          <small>收益风险比：{profitFactor != null ? formatNumber(profitFactor) : '—'}</small>
        </div>
      </div>
    </section>
  );
}

export default BacktestPerformanceSummary;
