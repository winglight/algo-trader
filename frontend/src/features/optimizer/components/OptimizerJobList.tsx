import PanelCard from '@features/dashboard/components/PanelCard';
import type { OptimizerFallbackMode, OptimizerJobItem } from '@features/optimizer/types';
import styles from './OptimizerJobList.module.css';

interface OptimizerJobListProps {
  jobs: OptimizerJobItem[];
  selectedId: string | null;
  fallbackMode: OptimizerFallbackMode;
  onSelect: (jobId: string) => void;
}

const statusClassName: Record<OptimizerJobItem['status'], string> = {
  pending: styles.statusPending,
  running: styles.statusRunning,
  completed: styles.statusCompleted,
  failed: styles.statusFailed
};

const statusLabel: Record<OptimizerJobItem['status'], string> = {
  pending: '排队中',
  running: '运行中',
  completed: '已完成',
  failed: '失败'
};

const formatProgress = (progress: number): string => {
  const value = Number.isFinite(progress) ? progress : 0;
  const percentage = Math.max(0, Math.min(1, value)) * 100;
  return `${percentage.toFixed(0)}%`;
};

const formatTimestamp = (value: string | null | undefined): string => {
  if (!value) {
    return '--';
  }
  try {
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) {
      return value;
    }
    return new Intl.DateTimeFormat('zh-CN', {
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit'
    }).format(date);
  } catch (error) {
    return value;
  }
};

const fallbackBadge = (mode: OptimizerFallbackMode) =>
  mode === 'websocket' ? '实时：WebSocket 推送' : '实时：HTTP 轮询';

function OptimizerJobList({ jobs, selectedId, fallbackMode, onSelect }: OptimizerJobListProps) {
  return (
    <PanelCard title="优化任务列表">
      <div className={styles.list}>
        <div className={styles.summaryRow}>
          <span>任务总数：{jobs.length}</span>
          <span>{fallbackBadge(fallbackMode)}</span>
        </div>
        {jobs.length === 0 ? (
          <div className={styles.empty}>暂无优化任务，提交后即可在此查看进度。</div>
        ) : (
          jobs.map((job) => {
            const isSelected = job.id === selectedId;
            const statusClass = statusClassName[job.status] ?? styles.statusPending;
            return (
              <button
                key={job.id}
                type="button"
                className={`${styles.item} ${isSelected ? styles.selected : ''}`}
                onClick={() => onSelect(job.id)}
              >
                <div className={styles.rowHeader}>
                  <span className={styles.jobId}>{job.id}</span>
                  <span className={`${styles.status} ${statusClass}`}>{statusLabel[job.status]}</span>
                </div>
                <div className={styles.metaRow}>
                  <span>策略：{job.strategyId}</span>
                  <span className={styles.separator}>·</span>
                  <span>目标：{job.objective}</span>
                </div>
                <div className={styles.progressRow}>
                  <div className={styles.progressBar}>
                    <div className={styles.progressTrack}>
                      <div
                        className={styles.progressValue}
                        style={{ width: `${Math.max(0, Math.min(1, job.progress)) * 100}%` }}
                      />
                    </div>
                  </div>
                  <span className={styles.progressLabel}>{formatProgress(job.progress)}</span>
                </div>
                <div className={styles.footerRow}>最近更新：{formatTimestamp(job.updatedAt)}</div>
              </button>
            );
          })
        )}
      </div>
    </PanelCard>
  );
}

export default OptimizerJobList;
