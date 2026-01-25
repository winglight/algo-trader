import styles from './BacktestDashboard.module.css';
import { useAppDispatch } from '@store/hooks';
import { deleteBacktestRunThunk } from '@store/thunks/backtest';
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
  const dispatch = useAppDispatch();

  const handleDelete = async (e: React.MouseEvent, runId: string) => {
    e.stopPropagation();
    if (window.confirm('确定要删除该回测任务及其所有产物吗？此操作不可恢复。')) {
      await dispatch(deleteBacktestRunThunk(runId));
    }
  };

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
                <div className={styles.runListItemContent}>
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
                  {isActive && (
                    <button
                      type="button"
                      onClick={(e) => handleDelete(e, run.id)}
                      className={styles.runListDeleteButton}
                      title="删除回测"
                      data-testid={`delete-run-${run.id}`}
                    >
                      删除
                    </button>
                  )}
                </div>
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