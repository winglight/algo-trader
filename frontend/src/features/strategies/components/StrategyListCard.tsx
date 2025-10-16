import type { KeyboardEvent as ReactKeyboardEvent, MouseEvent } from 'react';
import PanelCard from '@features/dashboard/components/PanelCard';
import type { StrategyItem } from '@features/dashboard/types';
import type { RequestStatus } from '@store/slices/strategiesSlice';
import styles from './StrategyListCard.module.css';

interface StrategyListCardProps {
  strategies: StrategyItem[];
  selectedId: string | null;
  operations: Record<string, RequestStatus>;
  onSelect: (strategyId: string) => void;
  onStart: (strategyId: string) => void;
  onStop: (strategyId: string) => void;
  onDelete: (strategyId: string) => void;
}

const modeLabel: Record<StrategyItem['mode'], string> = {
  live: '实盘',
  paper: '模拟盘',
  backtest: '回测'
};

const statusBadge = (status: StrategyItem['status']) => {
  switch (status) {
    case 'running':
      return { label: '运行中', className: `${styles.statusBadge} ${styles.statusRunning}` };
    case 'error':
      return { label: '异常', className: `${styles.statusBadge} ${styles.statusError}` };
    case 'starting':
      return { label: '启动中', className: `${styles.statusBadge} ${styles.statusStarting}` };
    case 'stopped':
    default:
      return { label: '已停止', className: `${styles.statusBadge} ${styles.statusStopped}` };
  }
};

const formatReturnRate = (value: number): string => {
  const rate = Number.isFinite(value) ? value : 0;
  const percent = rate * 100;
  const formatter = new Intl.NumberFormat('zh-CN', {
    maximumFractionDigits: 2,
    minimumFractionDigits: percent === 0 ? 0 : 2
  });
  return `${formatter.format(percent)}%`;
};

function StrategyListCard({
  strategies,
  selectedId,
  operations,
  onSelect,
  onStart,
  onStop,
  onDelete
}: StrategyListCardProps) {
  return (
    <PanelCard title="策略列表">
      <div className={styles.list}>
        {strategies.length === 0 ? (
          <div className={styles.empty}>暂无策略，等待创建或注册。</div>
        ) : (
          strategies.map((strategy) => {
            const badge = statusBadge(strategy.status);
            const operationStatus = operations[strategy.id] ?? 'idle';
            const isLoading = operationStatus === 'loading';
            const isSelected = strategy.id === selectedId;
            const handleStartStop = (event: MouseEvent<HTMLButtonElement>) => {
              event.stopPropagation();
              if (isLoading) {
                return;
              }
              if (strategy.status === 'running') {
                onStop(strategy.id);
              } else {
                onStart(strategy.id);
              }
            };
            const handleDelete = (event: MouseEvent<HTMLButtonElement>) => {
              event.stopPropagation();
              if (isLoading) {
                return;
              }
              const confirmed = window.confirm(`确认删除策略 ${strategy.name}? 删除后不可恢复。`);
              if (!confirmed) {
                return;
              }
              onDelete(strategy.id);
            };
            const handleKeyDown = (event: ReactKeyboardEvent<HTMLDivElement>) => {
              if (event.key === 'Enter' || event.key === ' ') {
                event.preventDefault();
                onSelect(strategy.id);
              }
            };
            return (
              <div
                key={strategy.id}
                className={`${styles.item} ${isSelected ? styles.selected : ''}`}
                onClick={() => onSelect(strategy.id)}
                onKeyDown={handleKeyDown}
                role="button"
                tabIndex={0}
              >
                <div className={styles.details}>
                  <div className={styles.nameRow}>
                    <span className={styles.name}>{strategy.name}</span>
                    <span className={badge.className}>{badge.label}</span>
                  </div>
                  <div className={styles.meta}>
                    <span>{strategy.symbol}</span>
                    <span className={styles.separator}>·</span>
                    <span>{modeLabel[strategy.mode] ?? strategy.mode}</span>
                    {strategy.lastSignal ? (
                      <>
                        <span className={styles.separator}>·</span>
                        <span>最新信号：{strategy.lastSignal}</span>
                      </>
                    ) : null}
                  </div>
                  <div className={styles.statsRow}>
                    <span className={styles.returnLabel}>年化收益</span>
                    <span
                      className={
                        strategy.returnRate >= 0 ? styles.returnPositive : styles.returnNegative
                      }
                    >
                      {formatReturnRate(strategy.returnRate)}
                    </span>
                  </div>
                  {strategy.lastUpdatedAt ? (
                    <div className={styles.updatedAt}>更新于 {strategy.lastUpdatedAt}</div>
                  ) : null}
                </div>
                <div className={styles.actions}>
                  <button
                    type="button"
                    className={styles.actionButton}
                    onClick={handleStartStop}
                    disabled={isLoading}
                  >
                    {isLoading ? '处理中...' : strategy.status === 'running' ? '停止' : '启动'}
                  </button>
                  <button
                    type="button"
                    className={`${styles.actionButton} ${styles.deleteButton}`}
                    onClick={handleDelete}
                    disabled={isLoading}
                  >
                    删除
                  </button>
                </div>
              </div>
            );
          })
        )}
      </div>
    </PanelCard>
  );
}

export default StrategyListCard;
