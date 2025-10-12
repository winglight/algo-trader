import PanelCard from './PanelCard';
import styles from './StrategiesPanel.module.css';
import { StrategyItem } from '../types';

interface StrategiesPanelProps {
  strategies: StrategyItem[];
  onInspect: (strategy: StrategyItem) => void;
  onToggle: (strategy: StrategyItem) => void;
  onRefresh?: () => void;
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

function StrategiesPanel({ strategies, onInspect, onToggle, onRefresh }: StrategiesPanelProps) {
  return (
    <PanelCard
      title="策略列表"
      subtitle="策略运行状态与绩效"
      actions={[onRefresh ? { label: '刷新', onClick: onRefresh } : null].filter(Boolean) as { label: string; onClick?: () => void }[]}
    >
      <div className={styles.list}>
        {strategies.map((strategy) => {
          const status = getStatusBadge(strategy.status);
          const isPositive = strategy.returnRate >= 0;
          return (
            <div key={strategy.id} className={styles.item}>
              <div className={styles.details}>
                <div className={styles.nameRow}>
                  <button type="button" className={styles.nameButton} onClick={() => onInspect(strategy)}>
                    {strategy.name}
                  </button>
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
                <button type="button" className={styles.actionButton} onClick={() => onInspect(strategy)}>
                  详情
                </button>
                <button type="button" className={styles.actionButton} onClick={() => onToggle(strategy)}>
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
