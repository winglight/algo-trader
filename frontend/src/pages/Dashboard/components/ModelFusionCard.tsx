import type { ModelOpsOverviewPayload } from '@services/integration';
import styles from './ModelFusionCard.module.css';

interface ModelFusionCardProps {
  data?: ModelOpsOverviewPayload | null;
  loading?: boolean;
  error?: string | null;
  onRetry?: () => void;
}

const formatDateTime = (value?: string | null): string => {
  if (!value) {
    return '—';
  }
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return value;
  }
  return date.toLocaleString('zh-CN', {
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false
  });
};

const renderState = (message: string, isError = false, onRetry?: () => void) => (
  <div>
    <p className={`${styles.stateMessage} ${isError ? styles.error : ''}`}>{message}</p>
    {isError && onRetry ? (
      <button type="button" className={styles.retryButton} onClick={onRetry}>
        重新加载
      </button>
    ) : null}
  </div>
);

function ModelFusionCard({ data, loading = false, error = null, onRetry }: ModelFusionCardProps) {
  if (loading) {
    return (
      <section className={styles.card} aria-busy="true">
        <div className={styles.header}>
          <h3 className={styles.title}>模型融合状态</h3>
          <span className={styles.status}>加载中</span>
        </div>
        {renderState('正在加载模型融合概览...', false)}
      </section>
    );
  }

  if (error) {
    return (
      <section className={styles.card} aria-live="polite">
        <div className={styles.header}>
          <h3 className={styles.title}>模型融合状态</h3>
          <span className={`${styles.status} ${styles.error}`}>加载失败</span>
        </div>
        {renderState(error, true, onRetry)}
      </section>
    );
  }

  if (!data) {
    return (
      <section className={styles.card}>
        <div className={styles.header}>
          <h3 className={styles.title}>模型融合状态</h3>
          <span className={styles.status}>暂无数据</span>
        </div>
        {renderState('暂未获取到模型训练概览，可稍后刷新查看。')}
      </section>
    );
  }

  const { activeModel, fusion, recentJobs, recentResults } = data;
  const metricsEntries = Object.entries(activeModel?.metrics ?? {}).slice(0, 3);
  const latestResult = recentResults[recentResults.length - 1] ?? null;
  const latestJob = recentJobs[0] ?? null;

  return (
    <section className={styles.card}>
      <div className={styles.header}>
        <h3 className={styles.title}>模型融合状态</h3>
        <span className={styles.status}>
          {activeModel ? `激活版本：${activeModel.version}` : '未激活模型'}
        </span>
      </div>

      <div className={styles.metrics}>
        <div className={styles.metric}>
          <span className={styles.metricLabel}>融合策略</span>
          <span className={styles.metricValue}>{fusion.strategy.toUpperCase()}</span>
        </div>
        <div className={styles.metric}>
          <span className={styles.metricLabel}>新闻模型</span>
          <span className={styles.metricValue}>{fusion.newsModelVersion ?? '未设置'}</span>
        </div>
        <div className={styles.metric}>
          <span className={styles.metricLabel}>信号阈值</span>
          <span className={styles.metricValue}>{fusion.confidenceThreshold.toFixed(2)}</span>
        </div>
        <div className={styles.metric}>
          <span className={styles.metricLabel}>新闻权重</span>
          <span className={styles.metricValue}>{fusion.newsWeight.toFixed(2)}</span>
        </div>
        {metricsEntries.map(([key, value]) => (
          <div key={key} className={styles.metric}>
            <span className={styles.metricLabel}>{key}</span>
            <span className={styles.metricValue}>{value.toFixed(3)}</span>
          </div>
        ))}
      </div>

      <div className={styles.jobList}>
        <div className={styles.jobItem}>
          <span>最新任务：</span>
          {latestJob ? (
            <span>
              <span className={styles.highlight}>{latestJob.jobType === 'training' ? '训练' : '调优'}</span>
              {' · '}
              {latestJob.status}
              {' · '}
              {formatDateTime(latestJob.submittedAt)}
            </span>
          ) : (
            <span>暂无任务</span>
          )}
        </div>
        <div className={styles.jobItem}>
          <span>最新结果：</span>
          {latestResult ? (
            <span>
              <span className={styles.highlight}>{latestResult.status}</span>
              {' · '}
              {formatDateTime(latestResult.timestamp)}
            </span>
          ) : (
            <span>暂无回传</span>
          )}
        </div>
        <div className={styles.jobItem}>
          <span>激活时间：</span>
          <span>{formatDateTime(activeModel?.activatedAt ?? null)}</span>
        </div>
      </div>
    </section>
  );
}

export default ModelFusionCard;
