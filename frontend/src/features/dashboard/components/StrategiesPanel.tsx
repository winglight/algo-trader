import PanelCard from './PanelCard';
import styles from './StrategiesPanel.module.css';
import { StrategyItem } from '../types';

interface StrategiesPanelProps {
  strategies: StrategyItem[];
}

function getStatusBadge(status: StrategyItem['status']) {
  switch (status) {
    case 'running':
      return { label: '运行中', className: `${styles.statusBadge} ${styles.statusRunning}` };
    case 'stopped':
      return { label: '已停止', className: `${styles.statusBadge} ${styles.statusStopped}` };
    case 'error':
      return { label: '异常', className: `${styles.statusBadge} ${styles.statusError}` };
    case 'starting':
    default:
      return { label: '启动中', className: `${styles.statusBadge} ${styles.statusStarting}` };
  }
}

function StrategiesPanel({ strategies }: StrategiesPanelProps) {
  return (
    <PanelCard
      title="策略控制"
      subtitle="策略运行状态与绩效"
      actions={[{ label: '新增策略' }]}
    >
      <div className={styles.list}>
        {strategies.map((strategy) => {
          const status = getStatusBadge(strategy.status);
          const isPositive = strategy.returnRate >= 0;
          return (
            <div key={strategy.id} className={styles.item}>
              <div className={styles.details}>
                <div className={styles.nameRow}>
                  <span className={styles.name}>{strategy.name}</span>
                  <span className={status.className}>{status.label}</span>
                </div>
                <div className={styles.meta}>
                  {strategy.symbol} · {strategy.mode === 'live' ? '实盘' : strategy.mode === 'paper' ? '模拟盘' : '回测'}
                  {strategy.lastSignal ? ` · 最新信号：${strategy.lastSignal}` : ''}
                </div>
                <div className={isPositive ? styles.returnPositive : styles.returnNegative}>
                  年化收益 {(strategy.returnRate * 100).toFixed(2)}%
                </div>
              </div>
              <div className={styles.actions}>
                <button type="button" className={styles.actionButton}>
                  详情
                </button>
                <button type="button" className={styles.actionButton}>
                  {strategy.status === 'running' ? '停止' : '启动'}
                </button>
              </div>
            </div>
          );
        })}
      </div>
    </PanelCard>
  );
}

export default StrategiesPanel;
