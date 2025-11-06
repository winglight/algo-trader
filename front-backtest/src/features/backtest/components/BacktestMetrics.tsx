import styles from './BacktestDashboard.module.css';
import type { BacktestMetricAggregate, BacktestMetricPoint, BacktestRunStatus } from '../types';

export interface BacktestMetricsProps {
  metrics: BacktestMetricPoint[];
  aggregates?: BacktestMetricAggregate[];
  runStatus?: BacktestRunStatus | null;
  lastUpdatedAt?: string | null;
}

const formatNumber = (value: number): string =>
  new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 2 }).format(value);

const isPercentMetric = (metric: string): boolean => {
  const key = metric.toLowerCase();
  return (
    key.includes('rate') ||
    key.includes('ratio') ||
    key.includes('收益率') ||
    key.includes('回撤') ||
    key.includes('胜率') ||
    key.includes('收益%')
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

const collectLatestMetrics = (metrics: BacktestMetricPoint[]): BacktestMetricPoint[] => {
  if (!metrics.length) {
    return [];
  }
  const latestByMetric = new Map<string, BacktestMetricPoint>();
  for (const point of metrics) {
    const prev = latestByMetric.get(point.metric);
    if (!prev || new Date(point.timestamp) > new Date(prev.timestamp)) {
      latestByMetric.set(point.metric, point);
    }
  }
  return [...latestByMetric.values()].sort((a, b) => a.metric.localeCompare(b.metric));
};

const finalStates: BacktestRunStatus[] = ['completed', 'failed', 'cancelled'];

export function BacktestMetrics({
  metrics,
  aggregates,
  runStatus,
  lastUpdatedAt
}: BacktestMetricsProps) {
  const realtimeMetrics = aggregates?.length
    ? aggregates
        .map((aggregate) => aggregate.latest)
        .filter((point): point is BacktestMetricPoint => Boolean(point))
        .sort((a, b) => a.metric.localeCompare(b.metric))
    : collectLatestMetrics(metrics);

  const finalSummaries = (aggregates ?? [])
    .filter((aggregate) => aggregate.latest)
    .map((aggregate) => ({
      metric: aggregate.metric,
      latest: aggregate.latest,
      min: aggregate.min,
      max: aggregate.max,
      average: aggregate.average,
      first: aggregate.first,
      count: aggregate.count
    }));

  const hasRealtime = realtimeMetrics.length > 0;
  const hasFinal = finalSummaries.length > 0;

  if (!hasRealtime && !hasFinal) {
    return (
      <div className={styles.metricsEmpty} data-testid="backtest-metrics-empty">
        <div>
          <h3>回测指标</h3>
          <p>暂无指标数据。</p>
        </div>
      </div>
    );
  }

  const showFinalSection = hasFinal || (runStatus && finalStates.includes(runStatus));
  const sectionUpdatedAt = lastUpdatedAt ? new Date(lastUpdatedAt).toLocaleString('zh-CN') : null;

  return (
    <div className={styles.metricsContainer} data-testid="backtest-metrics">
      <section className={styles.metricSection}>
        <div className={styles.metricSectionHeader}>
          <h3>实时指标</h3>
          {sectionUpdatedAt ? <small>更新于：{sectionUpdatedAt}</small> : null}
        </div>
        {hasRealtime ? (
          <ul className={styles.metricList}>
            {realtimeMetrics.map((point) => (
              <li key={`${point.metric}-realtime`} className={styles.metricItem}>
                <strong>{point.metric}</strong>
                <span>{formatMetricValue(point.metric, point.value)}</span>
                <small>{new Date(point.timestamp).toLocaleString('zh-CN')}</small>
              </li>
            ))}
          </ul>
        ) : (
          <p className={styles.metricHint}>暂无实时指标数据。</p>
        )}
      </section>
      {showFinalSection ? (
        <section className={styles.metricSection}>
          <div className={styles.metricSectionHeader}>
            <h3>最终指标</h3>
            {runStatus && finalStates.includes(runStatus) ? (
              <span className={styles.metricBadge}>运行已结束</span>
            ) : (
              <span className={styles.metricBadgeMuted}>统计中</span>
            )}
          </div>
          {hasFinal ? (
            <ul className={styles.metricList}>
              {finalSummaries.map((summary) => (
                <li key={`${summary.metric}-final`} className={styles.metricItem}>
                  <strong>{summary.metric}</strong>
                  <span>{formatMetricValue(summary.metric, summary.latest?.value ?? null)}</span>
                  <small>
                    范围：{formatMetricValue(summary.metric, summary.min)} ~{' '}
                    {formatMetricValue(summary.metric, summary.max)} · 均值：
                    {formatMetricValue(summary.metric, summary.average)} · 样本：{summary.count}
                  </small>
                </li>
              ))}
            </ul>
          ) : (
            <p className={styles.metricHint}>暂无可用的最终统计。</p>
          )}
        </section>
      ) : null}
    </div>
  );
}

export default BacktestMetrics;