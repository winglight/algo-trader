import PanelCard from '@features/dashboard/components/PanelCard';
import type {
  OptimizerDomCoverageEntry,
  OptimizerFallbackMode,
  OptimizerJobItem
} from '@features/optimizer/types';
import type { RequestStatus } from '@store/slices/optimizerSlice';
import styles from './OptimizerJobList.module.css';

interface OptimizerJobListProps {
  jobs: OptimizerJobItem[];
  selectedId: string | null;
  fallbackMode: OptimizerFallbackMode;
  domCoverage: OptimizerDomCoverageEntry[];
  domCoverageStatus: RequestStatus;
  domCoverageError?: string;
  onReloadDomCoverage?: () => void;
  onSelect: (jobId: string) => void;
  showDomCoverage?: boolean;
  onDelete?: (jobId: string) => void;
  deletionStatus?: Record<string, RequestStatus>;
  deletionError?: Record<string, string | undefined>;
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

const toDisplayTime = (value: string | null): string => {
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

const formatCoverageRange = (entry: OptimizerDomCoverageEntry | null): string => {
  if (!entry) {
    return '--';
  }
  const start = toDisplayTime(entry.startAt);
  const end = toDisplayTime(entry.endAt);
  if (start === '--' && end === '--') {
    return '--';
  }
  if (start === '--') {
    return end;
  }
  if (end === '--') {
    return start;
  }
  return `${start} ~ ${end}`;
};

const coverageStatusSummary = (
  status: RequestStatus,
  entry: OptimizerDomCoverageEntry | null,
  error?: string
): string => {
  if (status === 'loading') {
    return '正在刷新 DOM 覆盖信息...';
  }
  if (status === 'failed') {
    return error ?? '查询 DOM 覆盖信息失败';
  }
  if (status === 'succeeded' && entry) {
    return entry.generatedAt ? `更新于 ${toDisplayTime(entry.generatedAt)}` : '已获取最新覆盖信息';
  }
  return '等待加载 DOM 覆盖信息';
};

const MANUAL_DOCS_URL = '/docs/optimizer/dom-coverage';

function OptimizerJobList({
  jobs,
  selectedId,
  fallbackMode,
  domCoverage,
  domCoverageStatus,
  domCoverageError,
  onReloadDomCoverage,
  onSelect,
  showDomCoverage = true,
  onDelete,
  deletionStatus = {},
  deletionError = {}
}: OptimizerJobListProps) {
  const latestCoverage = domCoverage[0] ?? null;
  const coverageSummary = coverageStatusSummary(domCoverageStatus, latestCoverage, domCoverageError);
  const realtimeDomEnabled = fallbackMode === 'websocket';
  const hasCoverageData = domCoverage.length > 0;
  const shouldShowCoverageCard = showDomCoverage && realtimeDomEnabled && hasCoverageData;
  const shouldShowCoverageNotice =
    showDomCoverage && (!realtimeDomEnabled || !hasCoverageData || domCoverageStatus === 'failed');
  const isLoadingCoverage = showDomCoverage && domCoverageStatus === 'loading';
  return (
    <PanelCard title="优化任务列表">
      <div className={styles.list}>
        {shouldShowCoverageCard ? (
          <div className={styles.coverageCard}>
            <div className={styles.coverageHeader}>
              <div>
                <div className={styles.coverageTitle}>DOM 覆盖</div>
                <div className={styles.coverageSubtitle}>{fallbackBadge(fallbackMode)}</div>
              </div>
              {onReloadDomCoverage ? (
                <button type="button" className={styles.coverageAction} onClick={onReloadDomCoverage}>
                  刷新
                </button>
              ) : null}
            </div>
            <div className={styles.coverageBody}>
              <div>
                <span className={styles.coverageLabel}>状态</span>
                <span className={styles.coverageValue}>
                  {domCoverageStatus === 'failed'
                    ? '失败'
                    : domCoverageStatus === 'loading'
                    ? '加载中'
                    : latestCoverage?.status ?? '暂无数据'}
                </span>
              </div>
              <div>
                <span className={styles.coverageLabel}>时间范围</span>
                <span className={styles.coverageValue}>{formatCoverageRange(latestCoverage)}</span>
              </div>
              <div>
                <span className={styles.coverageLabel}>样本数量</span>
                <span className={styles.coverageValue}>
                  {latestCoverage ? latestCoverage.samples.toLocaleString() : '--'}
                </span>
              </div>
            </div>
            <div className={styles.coverageFooter}>{coverageSummary}</div>
          </div>
        ) : null}
        {shouldShowCoverageNotice ? (
          <div className={styles.coverageNotice}>
            <div className={styles.coverageNoticeTitle}>DOM 覆盖</div>
            {isLoadingCoverage ? (
              <p className={styles.coverageNoticeMessage}>正在刷新 DOM 覆盖信息...</p>
            ) : (
              <p className={styles.coverageNoticeMessage}>
                数据需手动加载，查看{' '}
                <a className={styles.coverageNoticeLink} href={MANUAL_DOCS_URL} target="_blank" rel="noreferrer">
                  操作说明
                </a>
                。
              </p>
            )}
            {domCoverageStatus === 'failed' && domCoverageError ? (
              <p className={styles.coverageNoticeError}>{domCoverageError}</p>
            ) : null}
          </div>
        ) : null}
        <div className={styles.summaryRow}>任务总数：{jobs.length}</div>
        {jobs.length === 0 ? (
          <div className={styles.empty}>暂无优化任务，计划运行后会自动创建并展示最新进度。</div>
        ) : (
          jobs.map((job) => {
            const isSelected = job.id === selectedId;
            const statusClass = statusClassName[job.status] ?? styles.statusPending;
            const currentDeletionStatus = deletionStatus[job.id];
            const currentDeletionError = deletionError[job.id];
            const isDeleting = currentDeletionStatus === 'loading';
            const deleteFailed = currentDeletionStatus === 'failed';
            return (
              <div
                key={job.id}
                role="button"
                tabIndex={0}
                aria-pressed={isSelected}
                className={`${styles.item} ${isSelected ? styles.selected : ''}`}
                onClick={() => onSelect(job.id)}
                onKeyDown={(event) => {
                  if (event.key === 'Enter' || event.key === ' ') {
                    event.preventDefault();
                    onSelect(job.id);
                  }
                }}
              >
                <div className={styles.rowHeader}>
                  <div className={styles.rowHeaderMain}>
                    <span className={styles.jobId}>{job.id}</span>
                    <span className={`${styles.status} ${statusClass}`}>{statusLabel[job.status]}</span>
                  </div>
                  {onDelete ? (
                    <div className={styles.rowHeaderActions}>
                      <button
                        type="button"
                        className={`${styles.deleteButton} ${isDeleting ? styles.deleteButtonBusy : ''}`}
                        onClick={(event) => {
                          event.stopPropagation();
                          if (!isDeleting) {
                            onDelete(job.id);
                          }
                        }}
                        disabled={isDeleting}
                      >
                        {isDeleting ? '删除中...' : '删除任务'}
                      </button>
                    </div>
                  ) : null}
                </div>
                {deleteFailed ? (
                  <div className={styles.deleteError} role="status">
                    删除失败：{currentDeletionError ?? '请稍后重试'}
                  </div>
                ) : null}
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
              </div>
            );
          })
        )}
      </div>
    </PanelCard>
  );
}

export default OptimizerJobList;
