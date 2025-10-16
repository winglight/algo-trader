import type { KeyboardEvent as ReactKeyboardEvent, MouseEvent } from 'react';
import PanelCard from '@features/dashboard/components/PanelCard';
import type {
  StrategyItem,
  StrategyMetricsSnapshot,
  StrategyPerformanceSnapshot
} from '@features/dashboard/types';
import type { RequestStatus } from '@store/slices/strategiesSlice';
import styles from './StrategyListCard.module.css';

interface StrategyListCardProps {
  strategies: StrategyItem[];
  selectedId: string | null;
  operations: Record<string, RequestStatus>;
  metricsById?: Record<string, StrategyMetricsSnapshot | null>;
  performanceById?: Record<string, StrategyPerformanceSnapshot | null>;
  onSelect: (strategyId: string) => void;
  onStart: (strategyId: string) => void;
  onStop: (strategyId: string) => void;
  onEdit: (strategyId: string) => void;
}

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

const parseNumeric = (value: unknown): number | null => {
  if (typeof value === 'number' && Number.isFinite(value)) {
    return value;
  }
  if (typeof value === 'string') {
    const normalized = value.replace(/,/g, '');
    const parsed = Number(normalized);
    if (Number.isFinite(parsed)) {
      return parsed;
    }
  }
  return null;
};

const pickNumericValue = (
  source: Record<string, number | string | null | undefined> | undefined,
  keys: string[]
): number | null => {
  if (!source) {
    return null;
  }
  for (const key of keys) {
    if (key in source) {
      const value = parseNumeric(source[key]);
      if (value !== null) {
        return value;
      }
    }
  }
  return null;
};

const getDailyStats = (
  strategy: StrategyItem,
  metricsById: Record<string, StrategyMetricsSnapshot | null>,
  performanceById: Record<string, StrategyPerformanceSnapshot | null>
) => {
  const performanceSnapshot = performanceById[strategy.id] ?? strategy.performanceSnapshot ?? null;
  const metricsSnapshot = metricsById[strategy.id] ?? strategy.metricsSnapshot ?? null;

  const isDailyPerformance = performanceSnapshot?.period === 'day' ? performanceSnapshot : null;

  const pnlKeys = [
    'dailyPnl',
    'daily_pnl',
    'intradayPnl',
    'intraday_pnl',
    'pnl',
    'todayPnl',
    'today_pnl'
  ];
  const tradesKeys = [
    'dailyTrades',
    'daily_trades',
    'intradayTrades',
    'intraday_trades',
    'tradeCount',
    'trades',
    'orderCount',
    'orders',
    'daily_order_count'
  ];

  let dailyPnl = isDailyPerformance
    ? pickNumericValue(isDailyPerformance.summary as Record<string, number | string | null>, pnlKeys)
    : null;

  let dailyTrades = isDailyPerformance
    ? pickNumericValue(
        isDailyPerformance.summary as Record<string, number | string | null>,
        tradesKeys
      )
    : null;

  if (dailyTrades === null && typeof isDailyPerformance?.totalOrders === 'number') {
    dailyTrades = isDailyPerformance.totalOrders;
  }

  if (dailyPnl === null && metricsSnapshot) {
    dailyPnl = pickNumericValue(metricsSnapshot.metrics, pnlKeys);
  }

  if (dailyTrades === null && metricsSnapshot) {
    dailyTrades = pickNumericValue(metricsSnapshot.metrics, tradesKeys);
  }

  return {
    dailyPnl,
    dailyTrades: dailyTrades !== null ? Math.round(dailyTrades) : null
  };
};

const formatPnl = (value: number | null): string => {
  if (value === null) {
    return '—';
  }
  const formatter = new Intl.NumberFormat('zh-CN', {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2
  });
  return formatter.format(value);
};

const formatTrades = (value: number | null): string => {
  if (value === null) {
    return '—';
  }
  return value.toString();
};

function StrategyListCard({
  strategies,
  selectedId,
  operations,
  metricsById = {},
  performanceById = {},
  onSelect,
  onStart,
  onStop,
  onEdit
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
            const { dailyPnl, dailyTrades } = getDailyStats(
              strategy,
              metricsById,
              performanceById
            );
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
            const handleEdit = (event: MouseEvent<HTMLButtonElement>) => {
              event.stopPropagation();
              if (isLoading) {
                return;
              }
              onEdit(strategy.id);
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
                className={`${styles.card} ${isSelected ? styles.selected : ''}`}
                onClick={() => onSelect(strategy.id)}
                onKeyDown={handleKeyDown}
                role="button"
                tabIndex={0}
              >
                <div className={styles.cardContent}>
                  <div className={styles.cardHeader}>
                    <div className={styles.titleGroup}>
                      <span className={styles.name}>{strategy.name}</span>
                      <span className={styles.symbol}>{strategy.symbol}</span>
                    </div>
                    <span className={badge.className}>{badge.label}</span>
                  </div>
                  <div className={styles.metrics}>
                    <div className={styles.metricItem}>
                      <span className={styles.metricLabel}>日内 PnL</span>
                      <span
                        className={`${styles.metricValue} ${
                          dailyPnl === null
                            ? ''
                            : dailyPnl >= 0
                            ? styles.valuePositive
                            : styles.valueNegative
                        }`}
                      >
                        {formatPnl(dailyPnl)}
                      </span>
                    </div>
                    <div className={styles.metricItem}>
                      <span className={styles.metricLabel}>日内交易次数</span>
                      <span className={styles.metricValue}>{formatTrades(dailyTrades)}</span>
                    </div>
                  </div>
                </div>
                <div className={styles.actionsRow}>
                  <button
                    type="button"
                    className={`${styles.actionButton} ${styles.secondaryButton}`}
                    onClick={handleEdit}
                    disabled={isLoading}
                  >
                    编辑
                  </button>
                  <button
                    type="button"
                    className={`${styles.actionButton} ${styles.primaryButton}`}
                    onClick={handleStartStop}
                    disabled={isLoading}
                  >
                    {isLoading ? '处理中...' : strategy.status === 'running' ? '停止' : '启动'}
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
