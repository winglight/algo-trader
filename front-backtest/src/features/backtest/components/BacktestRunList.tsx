import styles from './BacktestDashboard.module.css';
import type { BacktestRunSummary } from '../types';

export interface BacktestRunListProps {
  runs: BacktestRunSummary[];
  selectedRunId: string | null;
  onSelect: (runId: string) => void;
}

const STATUS_LABEL: Record<string, string> = {
  pending: '排队',
  running: '运行中',
  paused: '已暂停',
  completed: '已完成',
  failed: '失败',
  cancelled: '已取消'
};

export function BacktestRunList({ runs, selectedRunId, onSelect }: BacktestRunListProps) {
  return (
    <div className={styles.runListPanel} data-testid="backtest-run-list">
      <div className={styles.runListHeader}>
        <h3>回测任务</h3>
        <span className={styles.runListCount}>{runs.length}</span>
      </div>
      {runs.length ? (
        <ul className={styles.runListItems}>
          {runs.map((run) => {
            const isActive = run.id === selectedRunId;
            return (
              <li key={run.id} className={styles.runListItem}>
                <button
                  type="button"
                  onClick={() => onSelect(run.id)}
                  aria-pressed={isActive}
                  className={isActive ? `${styles.runListButton} ${styles.runListButtonActive}` : styles.runListButton}
                  data-testid={`backtest-run-${run.id}`}
                >
                  <span className={styles.runListTitle}>{run.name || run.id}</span>
                  <span className={styles.runListMeta}>
                    {STATUS_LABEL[run.status] ?? run.status} ·{' '}
                    {new Date(run.updatedAt).toLocaleString('zh-CN')}
                  </span>
                </button>
              </li>
            );
          })}
        </ul>
      ) : (
        <div className={styles.runListEmpty}>
          <h4>暂无回测任务</h4>
          <p>通过右上角“新建回测”入口提交新的回测任务。</p>
        </div>
      )}
    </div>
  );
}

export default BacktestRunList;