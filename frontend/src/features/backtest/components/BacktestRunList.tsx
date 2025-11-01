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
      <h3>回测任务</h3>
      {runs.length ? (
        <ul>
          {runs.map((run) => (
            <li key={run.id}>
              <button
                type="button"
                onClick={() => onSelect(run.id)}
                aria-pressed={run.id === selectedRunId}
                data-testid={`backtest-run-${run.id}`}
              >
                <strong>{run.name || run.id}</strong>
                <br />
                <small>
                  {STATUS_LABEL[run.status] ?? run.status} ·{' '}
                  {new Date(run.updatedAt).toLocaleString('zh-CN')}
                </small>
              </button>
            </li>
          ))}
        </ul>
      ) : (
        <p>暂无回测任务。</p>
      )}
    </div>
  );
}

export default BacktestRunList;
