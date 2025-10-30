import { Heading, Text } from '@ui-kit';
import clsx from 'clsx';
import styles from './TrainingMonitorDrawer.module.css';

export interface TrainingStageState {
  name: string;
  status: 'pending' | 'running' | 'completed' | 'failed';
  progress?: number;
  completedAt?: string;
}

export interface TrainingLogEntry {
  timestamp: string;
  message: string;
}

export interface TrainingJobSnapshot {
  jobId: string;
  modelKey: string;
  datasetId: string;
  currentStage: string;
  status: TrainingJobSummary['status'] | 'running';
  progress: number;
  elapsedSeconds: number;
  gpuUtilisation?: number;
  memoryUtilisation?: number;
  stages: TrainingStageState[];
  logs: TrainingLogEntry[];
}

export interface TrainingJobSummary {
  modelKey: string;
  jobId: string;
  datasetId: string;
  status: 'succeeded' | 'failed' | 'cancelled';
  finishedAt?: string;
  metrics?: Record<string, number | string>;
  summary?: string;
}

export interface TrainingMonitorSnapshot {
  modelKey: string;
  activeJob: TrainingJobSnapshot | null;
  history: TrainingJobSummary[];
}

export type TrainingTelemetryEvent =
  | {
      type: 'training_progress_update';
      jobId: string;
      modelKey: string;
      datasetId: string;
      stage?: string;
      progress: number;
      elapsedSeconds?: number;
      gpuUtilisation?: number;
      memoryUtilisation?: number;
      message?: string;
      timestamp: string;
    }
  | {
      type: 'training_stage_completed';
      jobId: string;
      modelKey: string;
      datasetId: string;
      stage?: string;
      durationSeconds?: number;
      timestamp: string;
    }
  | {
      type: 'training_job_completed';
      jobId: string;
      modelKey: string;
      datasetId: string;
      status: 'succeeded' | 'cancelled';
      summary?: string;
      metrics?: Record<string, number | string>;
      timestamp: string;
    }
  | {
      type: 'training_job_failed';
      jobId: string;
      modelKey: string;
      datasetId: string;
      status: 'failed';
      summary?: string;
      metrics?: Record<string, number | string>;
      failureStage?: string;
      stacktraceHash?: string;
      timestamp: string;
    };

interface TrainingMonitorDrawerProps {
  open: boolean;
  onClose: () => void;
  snapshot: TrainingMonitorSnapshot | null;
  status: 'idle' | 'loading' | 'ready' | 'error';
  streamConnected: boolean;
  onRetry: () => void;
}

function formatDuration(seconds: number) {
  if (!Number.isFinite(seconds) || seconds <= 0) {
    return '—';
  }
  const minutes = Math.floor(seconds / 60);
  const remainingSeconds = Math.floor(seconds % 60);
  if (minutes === 0) {
    return `${remainingSeconds} 秒`;
  }
  return `${minutes} 分 ${remainingSeconds} 秒`;
}

function formatMetricSummary(metrics?: Record<string, number | string>) {
  if (!metrics) {
    return '—';
  }
  const entries = Object.entries(metrics);
  if (!entries.length) {
    return '—';
  }
  return entries
    .map(([name, value]) => `${name}: ${value}`)
    .join(' · ');
}

function statusBadge(status: TrainingJobSummary['status']) {
  switch (status) {
    case 'succeeded':
      return styles.historySuccess;
    case 'failed':
      return styles.historyFailed;
    default:
      return styles.historyCancelled;
  }
}

function resolveStageLabel(status: TrainingStageState['status']) {
  switch (status) {
    case 'completed':
      return '已完成';
    case 'failed':
      return '失败';
    case 'running':
      return '进行中';
    default:
      return '等待中';
  }
}

function ProgressBar({ value }: { value: number }) {
  const clamped = Math.min(100, Math.max(0, Math.round(value)));
  return (
    <div className={styles.progressBar} role="progressbar" aria-valuenow={clamped} aria-valuemin={0} aria-valuemax={100}>
      <div className={styles.progressValue} style={{ width: `${clamped}%` }} />
    </div>
  );
}

function TrainingMonitorDrawer({ open, onClose, snapshot, status, streamConnected, onRetry }: TrainingMonitorDrawerProps) {
  if (!open) {
    return null;
  }

  const activeJob = snapshot?.activeJob ?? null;

  return (
    <div className={styles.backdrop} role="presentation">
      <aside className={styles.drawer} role="complementary" aria-label="训练监控">
        <header className={styles.header}>
          <div>
            <Heading as="h2" level="section">
              训练监控
            </Heading>
            <Text tone="muted">
              {streamConnected ? '实时事件已连接' : '事件流未连接，展示最近快照'}
            </Text>
          </div>
          <button type="button" onClick={onClose} className={styles.closeButton}>
            关闭
          </button>
        </header>
        <div className={styles.body}>
          {status === 'loading' ? (
            <Text tone="muted">正在加载训练进度…</Text>
          ) : status === 'error' ? (
            <div className={styles.errorState}>
              <Text className={styles.error}>无法加载训练监控数据。</Text>
              <button type="button" onClick={onRetry} className={styles.retryButton}>
                重试
              </button>
            </div>
          ) : activeJob ? (
            <div className={styles.content}>
              <section className={styles.section}>
                <Heading as="h3" level="subsection">
                  当前任务
                </Heading>
                <div className={styles.activeMeta}>
                  <div>
                    <Text tone="muted">任务 ID</Text>
                    <Text>{activeJob.jobId}</Text>
                  </div>
                  <div>
                    <Text tone="muted">阶段</Text>
                    <Text>{activeJob.currentStage}</Text>
                  </div>
                  <div>
                    <Text tone="muted">耗时</Text>
                    <Text>{formatDuration(activeJob.elapsedSeconds)}</Text>
                  </div>
                  <div>
                    <Text tone="muted">GPU 利用率</Text>
                    <Text>{activeJob.gpuUtilisation !== undefined ? `${Math.round(activeJob.gpuUtilisation)}%` : '—'}</Text>
                  </div>
                  <div>
                    <Text tone="muted">显存占用</Text>
                    <Text>{activeJob.memoryUtilisation !== undefined ? `${Math.round(activeJob.memoryUtilisation)}%` : '—'}</Text>
                  </div>
                </div>
                <ProgressBar value={activeJob.progress} />
                <ul className={styles.stageList}>
                  {activeJob.stages.map((stage) => (
                    <li
                      key={stage.name}
                      className={clsx(
                        styles.stageItem,
                        stage.status === 'completed' && styles.stageCompleted,
                        stage.status === 'failed' && styles.stageFailed,
                        stage.status === 'running' && styles.stageRunning
                      )}
                    >
                      <div className={styles.stageHeader}>
                        <Heading as="h4" level="subsection">
                          {stage.name}
                        </Heading>
                        <span className={styles.stageStatus}>{resolveStageLabel(stage.status)}</span>
                      </div>
                      <ProgressBar value={stage.progress ?? 0} />
                      <Text tone="muted">{stage.completedAt ? new Date(stage.completedAt).toLocaleString() : '未完成'}</Text>
                    </li>
                  ))}
                </ul>
                <section className={styles.logSection} aria-label="最近日志">
                  <Heading as="h4" level="subsection">
                    最近日志
                  </Heading>
                  {activeJob.logs.length === 0 ? (
                    <Text tone="muted">暂无日志输出。</Text>
                  ) : (
                    <ul className={styles.logList}>
                      {activeJob.logs.map((log) => (
                        <li key={`${log.timestamp}-${log.message}`}>
                          <Text tone="muted">{new Date(log.timestamp).toLocaleTimeString()}</Text>
                          <Text>{log.message}</Text>
                        </li>
                      ))}
                    </ul>
                  )}
                </section>
              </section>
              <section className={styles.section} aria-label="历史记录">
                <Heading as="h3" level="subsection">
                  历史记录
                </Heading>
                {snapshot?.history?.length ? (
                  <ul className={styles.historyList}>
                    {snapshot.history.map((entry) => (
                      <li key={entry.jobId} className={styles.historyItem}>
                        <div className={styles.historyHeader}>
                          <span className={clsx(styles.historyStatus, statusBadge(entry.status))}>
                            {entry.status === 'succeeded' ? '成功' : entry.status === 'failed' ? '失败' : '已取消'}
                          </span>
                          <Text tone="muted">{entry.finishedAt ? new Date(entry.finishedAt).toLocaleString() : '进行中'}</Text>
                        </div>
                        <Text className={styles.historySummary}>{entry.summary ?? '—'}</Text>
                        <Text tone="muted" className={styles.historyMetrics}>
                          {formatMetricSummary(entry.metrics)}
                        </Text>
                      </li>
                    ))}
                  </ul>
                ) : (
                  <Text tone="muted">暂无历史记录。</Text>
                )}
              </section>
            </div>
          ) : (
            <Text tone="muted">暂无进行中的任务。选择模型后启动训练以查看进度。</Text>
          )}
        </div>
      </aside>
    </div>
  );
}

export default TrainingMonitorDrawer;
