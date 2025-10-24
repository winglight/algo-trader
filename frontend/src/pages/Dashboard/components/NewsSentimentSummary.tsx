import { Link } from 'react-router-dom';
import type { NewsOverviewPayload } from '@services/integration';
import styles from './NewsSentimentSummary.module.css';

interface NewsSentimentSummaryProps {
  data?: NewsOverviewPayload | null;
  loading?: boolean;
  error?: string | null;
  onRetry?: () => void;
}

const formatSentiment = (value: number): JSX.Element => {
  if (Number.isNaN(value)) {
    return <span className={styles.sentimentPositive}>0.00</span>;
  }
  const formatted = value.toFixed(2);
  if (value > 0.01) {
    return <span className={styles.sentimentPositive}>+{formatted}</span>;
  }
  if (value < -0.01) {
    return <span className={styles.sentimentNegative}>{formatted}</span>;
  }
  return <span className={styles.sentimentPositive}>0.00</span>;
};

const renderState = (message: string, isError = false, onRetry?: () => void) => (
  <div>
    <p className={`${styles.stateMessage} ${isError ? styles.error : ''}`}>{message}</p>
    {isError && onRetry ? (
      <button type="button" className={styles.linkButton} onClick={onRetry}>
        重新加载
      </button>
    ) : null}
  </div>
);

function NewsSentimentSummary({ data, loading = false, error = null, onRetry }: NewsSentimentSummaryProps) {
  if (loading) {
    return (
      <section className={styles.card} aria-busy="true">
        <div className={styles.header}>
          <h3 className={styles.title}>新闻情绪摘要</h3>
          <span className={styles.linkButton}>加载中</span>
        </div>
        {renderState('正在聚合新闻情绪数据...')}
      </section>
    );
  }

  if (error) {
    return (
      <section className={styles.card} aria-live="polite">
        <div className={styles.header}>
          <h3 className={styles.title}>新闻情绪摘要</h3>
        </div>
        {renderState(error, true, onRetry)}
      </section>
    );
  }

  if (!data) {
    return (
      <section className={styles.card}>
        <div className={styles.header}>
          <h3 className={styles.title}>新闻情绪摘要</h3>
        </div>
        {renderState('暂无新闻数据，请稍后刷新。')}
      </section>
    );
  }

  const { activeModel, symbolHeat, topHeadlines, recentSignals, pendingTrainingJobs } = data;
  const topSymbols = symbolHeat.slice(0, 3);
  const signals = recentSignals.slice(-3);
  const latestHeadline = topHeadlines[0] ?? null;

  return (
    <section className={styles.card}>
      <div className={styles.header}>
        <h3 className={styles.title}>新闻情绪摘要</h3>
        <Link to="/news-workbench" className={styles.linkButton}>
          查看详情
        </Link>
      </div>

      <div className={styles.list}>
        <div className={styles.listItem}>
          <span>活跃模型：</span>
          <span>{activeModel ? activeModel.version : '未激活'}</span>
        </div>
        <div className={styles.listItem}>
          <span>待训练任务：</span>
          <span>{pendingTrainingJobs}</span>
        </div>
        <div className={styles.listItem}>
          <span>热度榜：</span>
          <span>
            {topSymbols.length > 0
              ? topSymbols.map((entry) => `${entry.symbol}(${entry.articles})`).join(' · ')
              : '暂无数据'}
          </span>
        </div>
        <div className={styles.listItem}>
          <span>焦点事件：</span>
          <span>{latestHeadline ? latestHeadline.title : '暂无'}</span>
        </div>
      </div>

      <div className={styles.signalList}>
        {signals.length > 0 ? (
          signals.map((signal) => (
            <div key={signal.id} className={styles.signalCard}>
              <span className={styles.signalLabel}>{signal.modelVersion}</span>
              <span className={styles.signalValue}>{formatSentiment(signal.probability)}</span>
              <span className={styles.signalLabel}>{signal.symbols.join(', ') || '未标注'}</span>
            </div>
          ))
        ) : (
          <span className={styles.empty}>暂无实时信号</span>
        )}
      </div>
    </section>
  );
}

export default NewsSentimentSummary;
