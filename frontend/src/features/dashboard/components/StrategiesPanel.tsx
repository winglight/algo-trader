import PanelCard, { PanelAction } from './PanelCard';
import styles from './StrategiesPanel.module.css';
import type { StrategyItem } from '../types';

interface StrategiesPanelProps {
  strategies: StrategyItem[];
  onInspect: (strategy: StrategyItem) => void;
  onEdit: (strategy: StrategyItem) => void;
  onToggle: (strategy: StrategyItem) => void;
  onCreate: () => void;
  onRefresh?: () => void;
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

const formatPercent = (value: number | null | undefined): string => {
  if (typeof value !== 'number' || Number.isNaN(value)) {
    return '—';
  }
  return `${(value * 100).toFixed(2)}%`;
};

const formatDateTime = (value: string | null | undefined): string => {
  if (!value) {
    return '—';
  }
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return value;
  }
  return date.toLocaleString('zh-CN', { hour12: false });
};

const extractNumericMetric = (strategy: StrategyItem, candidates: string[]): number | null => {
  const metrics = strategy.metricsSnapshot?.metrics ?? {};
  for (const key of candidates) {
    const value = metrics[key];
    if (typeof value === 'number' && Number.isFinite(value)) {
      return value;
    }
    if (typeof value === 'string') {
      const parsed = Number(value);
      if (Number.isFinite(parsed)) {
        return parsed;
      }
    }
  }
  return null;
};

const formatLastSignal = (signal?: string | null): string => {
  if (!signal) {
    return '—';
  }
  return signal;
};

function StrategiesPanel({
  strategies,
  onInspect,
  onEdit,
  onToggle,
  onCreate,
  onRefresh
}: StrategiesPanelProps) {
  const actions: PanelAction[] = [
    { label: '新增', onClick: onCreate, variant: 'primary' },
    onRefresh ? { label: '刷新', onClick: onRefresh } : null
  ].filter(Boolean) as PanelAction[];

  return (
    <PanelCard title="策略列表" actions={actions}>
      <div className={styles.tableScroller}>
        <table className={styles.table}>
          <thead>
            <tr>
              <th>策略</th>
              <th>合约</th>
              <th>模式</th>
              <th>状态</th>
              <th>年化收益</th>
              <th>实时盈亏</th>
              <th>最新信号</th>
              <th>指标更新时间</th>
              <th>成交次数</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            {strategies.map((strategy) => {
              const statusClass = statusClassMap[strategy.status];
              const statusLabel = statusLabelMap[strategy.status];
              const pnlValue = extractNumericMetric(strategy, [
                'pnl',
                'unrealizedPnl',
                'unrealized_pnl',
                'dailyPnl',
                'daily_pnl'
              ]);
              const tradesCount = strategy.performanceSnapshot?.totalOrders ?? null;
              const metricsUpdatedAt = strategy.metricsSnapshot?.updatedAt ?? strategy.lastUpdatedAt ?? null;
              return (
                <tr key={strategy.id}>
                  <td>
                    <button type="button" className={styles.nameButton} onClick={() => onInspect(strategy)}>
                      {strategy.name}
                    </button>
                  </td>
                  <td className={styles.symbolCell}>{strategy.symbol}</td>
                  <td>{modeLabelMap[strategy.mode]}</td>
                  <td>
                    <span className={`${styles.statusBadge} ${statusClass}`}>{statusLabel}</span>
                  </td>
                  <td className={strategy.returnRate >= 0 ? styles.valuePositive : styles.valueNegative}>
                    {formatPercent(strategy.returnRate)}
                  </td>
                  <td className={pnlValue !== null && pnlValue < 0 ? styles.valueNegative : styles.valuePositive}>
                    {pnlValue === null ? '—' : pnlValue.toFixed(2)}
                  </td>
                  <td>{formatLastSignal(strategy.lastSignal)}</td>
                  <td>{formatDateTime(metricsUpdatedAt)}</td>
                  <td>{tradesCount ?? '—'}</td>
                  <td>
                    <div className={styles.rowActions}>
                      <button type="button" className={styles.actionButton} onClick={() => onInspect(strategy)}>
                        详情
                      </button>
                      <button type="button" className={styles.actionButton} onClick={() => onEdit(strategy)}>
                        编辑
                      </button>
                      <button type="button" className={styles.actionButton} onClick={() => onToggle(strategy)}>
                        {strategy.status === 'running' ? '停止' : '启动'}
                      </button>
                    </div>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </PanelCard>
  );
}

export default StrategiesPanel;
