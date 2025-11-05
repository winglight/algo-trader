import type { KeyboardEvent as ReactKeyboardEvent, MouseEvent } from 'react';
import { formatDailyPnl, formatDailyTrades, getStrategyDailyStats } from '@features/strategies/utils/dailyStats';
import PanelCard, { PanelAction } from './PanelCard';
import styles from './StrategiesPanel.module.css';
import type {
  StrategyItem,
  StrategyMetricsSnapshot,
  StrategyPerformanceSnapshot
} from '../types';

interface StrategiesPanelProps {
  strategies: StrategyItem[];
  onInspect: (strategy: StrategyItem) => void;
  onEdit: (strategy: StrategyItem) => void;
  onToggle: (strategy: StrategyItem) => void;
  onCreate: () => void;
  onRefresh?: () => void;
  metricsById?: Record<string, StrategyMetricsSnapshot | null | undefined>;
  performanceById?: Record<string, StrategyPerformanceSnapshot | null | undefined>;
  onSelectSymbol?: (symbol: string) => void;
}

const statusClassMap: Record<StrategyItem['status'], string> = {
  running: styles.statusRunning,
  stopped: styles.statusStopped,
  error: styles.statusError,
  starting: styles.statusStarting
};

const statusLabelMap: Record<StrategyItem['status'], string> = {
  running: '运行中',
  stopped: '已停止',
  error: '异常',
  starting: '启动中'
};

const modeLabelMap: Record<StrategyItem['mode'], string> = {
  live: '实盘',
  paper: '模拟盘',
  backtest: '回测'
};

function StrategiesPanel({
  strategies,
  onInspect,
  onEdit,
  onToggle,
  onCreate,
  onRefresh,
  metricsById,
  performanceById,
  onSelectSymbol
}: StrategiesPanelProps) {
  const actions: PanelAction[] = [
    { label: '新增', onClick: onCreate, variant: 'primary' },
    onRefresh ? { label: '刷新', onClick: onRefresh } : null
  ].filter(Boolean) as PanelAction[];

  return (
    <PanelCard title="策略列表" actions={actions}>
      {strategies.length === 0 ? (
        <div className={styles.empty}>暂无策略，点击“新增”快速创建。</div>
      ) : (
        <div className={styles.grid}>
          {strategies.map((strategy) => {
            const statusClass = statusClassMap[strategy.status];
            const statusLabel = statusLabelMap[strategy.status];
            const { dailyPnl, dailyTrades } = getStrategyDailyStats(strategy, {
              metrics: metricsById?.[strategy.id],
              performance: performanceById?.[strategy.id]
            });
            const pnlClass =
              dailyPnl === null
                ? ''
                : dailyPnl >= 0
                ? styles.valuePositive
                : styles.valueNegative;

            const handleInspect = () => {
              onInspect(strategy);
            };

            const handleKeyDown = (event: ReactKeyboardEvent<HTMLDivElement>) => {
              if (event.currentTarget !== event.target) {
                return;
              }
              if (event.key === 'Enter' || event.key === ' ') {
                event.preventDefault();
                handleInspect();
              }
            };

            const handleEdit = (event: MouseEvent<HTMLButtonElement>) => {
              event.stopPropagation();
              onEdit(strategy);
            };

            const handleToggle = (event: MouseEvent<HTMLButtonElement>) => {
              event.stopPropagation();
              onToggle(strategy);
            };

            const handleSymbolClick = (event: MouseEvent<HTMLButtonElement>) => {
              event.stopPropagation();
              const symbol = (strategy.symbol ?? '').trim();
              if (symbol) {
                onSelectSymbol?.(symbol);
              }
            };

            return (
              <div
                key={strategy.id}
                className={styles.card}
                onClick={handleInspect}
                onKeyDown={handleKeyDown}
                role="button"
                tabIndex={0}
              >
                <div className={styles.cardHeader}>
                  <div className={styles.titleGroup}>
                    <span className={styles.name}>{strategy.name}</span>
                    <div className={styles.meta}>
                      <button
                        type="button"
                        className={`${styles.symbol} ${styles.symbolLink}`}
                        onClick={handleSymbolClick}
                      >
                        {strategy.symbol}
                      </button>
                      <span className={styles.mode}>{modeLabelMap[strategy.mode]}</span>
                    </div>
                  </div>
                  <span className={`${styles.statusBadge} ${statusClass}`}>{statusLabel}</span>
                </div>
                <div className={styles.metrics}>
                  <div className={styles.metricItem}>
                    <span className={styles.metricLabel}>日内 PnL</span>
                    <span className={`${styles.metricValue} ${pnlClass}`}>
                      {formatDailyPnl(dailyPnl)}
                    </span>
                  </div>
                  <div className={styles.metricItem}>
                    <span className={styles.metricLabel}>日内交易次数</span>
                    <span className={styles.metricValue}>{formatDailyTrades(dailyTrades)}</span>
                  </div>
                </div>
                <div className={styles.actionsRow}>
                  <button
                    type="button"
                    className={`${styles.actionButton} ${styles.subtleButton}`}
                    onClick={handleEdit}
                  >
                    编辑
                  </button>
                  <button
                    type="button"
                    className={`${styles.actionButton} ${styles.primaryButton}`}
                    onClick={handleToggle}
                  >
                    {strategy.status === 'running' ? '停止' : '启动'}
                  </button>
                </div>
              </div>
            );
          })}
        </div>
      )}
    </PanelCard>
  );
}

export default StrategiesPanel;
