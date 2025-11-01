import styles from './BacktestDashboard.module.css';
import type { BacktestRunLogEntry } from '../types';

export interface BacktestRunLogProps {
  entries: BacktestRunLogEntry[];
}

const LEVEL_LABEL: Record<BacktestRunLogEntry['level'], string> = {
  info: '信息',
  warn: '警告',
  error: '错误',
  debug: '调试'
};

export function BacktestRunLog({ entries }: BacktestRunLogProps) {
  return (
    <div className={styles.logPanel} data-testid="backtest-log">
      <h3>运行日志</h3>
      <div style={{ flex: 1, overflow: 'auto' }}>
        {entries.length ? (
          <ul>
            {entries.map((entry) => (
              <li key={entry.id}>
                <strong>[{LEVEL_LABEL[entry.level]}]</strong> {entry.message}
                <br />
                <small>{new Date(entry.timestamp).toLocaleString('zh-CN')}</small>
              </li>
            ))}
          </ul>
        ) : (
          <p>暂无日志。</p>
        )}
      </div>
    </div>
  );
}

export default BacktestRunLog;
