import PanelCard from '@features/dashboard/components/PanelCard';
import type {
  StrategyFallbackMode,
  StrategyItem,
  StrategyMetricsSnapshot,
  StrategyPerformanceSnapshot
} from '@features/dashboard/types';
import styles from './StrategyDetailPanel.module.css';

interface StrategyDetailPanelProps {
  strategy: StrategyItem | null;
  metrics: StrategyMetricsSnapshot | null;
  performance: StrategyPerformanceSnapshot | null;
  fallbackMode: StrategyFallbackMode;
}

const modeLabel: Record<StrategyItem['mode'], string> = {
  live: '实盘模式',
  paper: '模拟盘模式',
  backtest: '回测模式'
};

const sideLabel = (side: string): string => {
  const normalized = side.toLowerCase();
  if (normalized.includes('buy')) {
    return '买入';
  }
  if (normalized.includes('sell')) {
    return '卖出';
  }
  return side.toUpperCase();
};

const formatNumber = (value: number | string, fractionDigits = 2): string => {
  if (typeof value === 'number' && Number.isFinite(value)) {
    return new Intl.NumberFormat('zh-CN', {
      maximumFractionDigits: fractionDigits,
      minimumFractionDigits: 0
    }).format(value);
  }
  if (typeof value === 'string') {
    const parsed = Number(value);
    if (Number.isFinite(parsed)) {
      return new Intl.NumberFormat('zh-CN', {
        maximumFractionDigits: fractionDigits,
        minimumFractionDigits: 0
      }).format(parsed);
    }
    return value;
  }
  return '—';
};

const formatDateTime = (value: string | null | undefined): string => {
  if (!value) {
    return '—';
  }
  try {
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) {
      return value;
    }
    return `${date.toLocaleString('zh-CN', {
      hour12: false
    })}`;
  } catch (error) {
    return value;
  }
};

const renderSchedule = (strategy: StrategyItem): JSX.Element | null => {
  const schedule = strategy.schedule;
  if (!schedule || schedule.windows.length === 0) {
    return null;
  }
  return (
    <div className={styles.section}>
      <div className={styles.sectionHeader}>交易时段</div>
      <div className={styles.scheduleList}>
        {schedule.windows.map((window) => (
          <div key={`${window.start}-${window.end}`} className={styles.scheduleItem}>
            <span>{window.start}</span>
            <span className={styles.scheduleSeparator}>→</span>
            <span>{window.end}</span>
          </div>
        ))}
      </div>
      <div className={styles.scheduleMeta}>
        {schedule.skipWeekends ? '周末不交易' : '周末允许交易'}
      </div>
    </div>
  );
};

const renderParameters = (strategy: StrategyItem): JSX.Element | null => {
  if (!strategy.parameters || strategy.parameters.length === 0) {
    return null;
  }
  return (
    <div className={styles.section}>
      <div className={styles.sectionHeader}>参数配置</div>
      <div className={styles.parameterGrid}>
        {strategy.parameters.map((parameter) => (
          <div key={parameter.name} className={styles.parameterItem}>
            <div className={styles.parameterName}>{parameter.label ?? parameter.name}</div>
            <div className={styles.parameterValue}>
              {typeof parameter.value === 'number' || typeof parameter.value === 'string'
                ? formatNumber(parameter.value)
                : parameter.value === null || parameter.value === undefined
                  ? '—'
                  : String(parameter.value)}
            </div>
            {parameter.description ? (
              <div className={styles.parameterDescription}>{parameter.description}</div>
            ) : null}
          </div>
        ))}
      </div>
    </div>
  );
};

const renderMetrics = (metrics: StrategyMetricsSnapshot | null): JSX.Element => {
  if (!metrics || Object.keys(metrics.metrics).length === 0) {
    return <div className={styles.empty}>暂无实时指标。</div>;
  }
  return (
    <div className={styles.metricGrid}>
      {Object.entries(metrics.metrics).map(([key, value]) => (
        <div key={key} className={styles.metricItem}>
          <div className={styles.metricKey}>{key}</div>
          <div className={styles.metricValue}>{formatNumber(value as number | string)}</div>
        </div>
      ))}
    </div>
  );
};

const renderPerformanceSummary = (performance: StrategyPerformanceSnapshot | null): JSX.Element => {
  if (!performance || Object.keys(performance.summary).length === 0) {
    return <div className={styles.empty}>暂无绩效摘要。</div>;
  }
  return (
    <div className={styles.metricGrid}>
      {Object.entries(performance.summary).map(([key, value]) => (
        <div key={key} className={styles.metricItem}>
          <div className={styles.metricKey}>{key}</div>
          <div className={styles.metricValue}>{value === null ? '—' : formatNumber(value as number | string)}</div>
        </div>
      ))}
    </div>
  );
};

const renderOrders = (performance: StrategyPerformanceSnapshot | null): JSX.Element => {
  const orders = performance?.orders ?? [];
  if (orders.length === 0) {
    return <div className={styles.empty}>暂无成交记录。</div>;
  }
  return (
    <div className={styles.tableWrapper}>
      <table className={styles.table}>
        <thead>
          <tr>
            <th>时间</th>
            <th>方向</th>
            <th>数量</th>
            <th>价格</th>
            <th>盈亏</th>
          </tr>
        </thead>
        <tbody>
          {orders.slice(0, 8).map((order) => (
            <tr key={order.id}>
              <td>{formatDateTime(order.timestamp)}</td>
              <td>{sideLabel(order.side)}</td>
              <td>{formatNumber(order.quantity, 4)}</td>
              <td>{formatNumber(order.price, 4)}</td>
              <td className={order.pnl && order.pnl < 0 ? styles.valueNegative : styles.valuePositive}>
                {order.pnl === null || order.pnl === undefined ? '—' : formatNumber(order.pnl, 2)}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
};

const statusBadge = (status: StrategyItem['status']) => {
  switch (status) {
    case 'running':
      return <span className={`${styles.statusBadge} ${styles.statusRunning}`}>运行中</span>;
    case 'error':
      return <span className={`${styles.statusBadge} ${styles.statusError}`}>异常</span>;
    case 'starting':
      return <span className={`${styles.statusBadge} ${styles.statusStarting}`}>启动中</span>;
    case 'stopped':
    default:
      return <span className={`${styles.statusBadge} ${styles.statusStopped}`}>已停止</span>;
  }
};

function StrategyDetailPanel({ strategy, metrics, performance, fallbackMode }: StrategyDetailPanelProps) {
  if (!strategy) {
    return (
      <div className={styles.stack}>
        <PanelCard title="策略详情" subtitle="选择策略以查看实时状态">
          <div className={styles.empty}>请在左侧列表中选择一个策略。</div>
        </PanelCard>
      </div>
    );
  }

  return (
    <div className={styles.stack}>
      <PanelCard title="策略详情" subtitle={modeLabel[strategy.mode] ?? strategy.mode}>
        {fallbackMode === 'http-polling' ? (
          <div className={styles.notice}>已进入 HTTP 轮询模式，数据刷新频率可能降低。</div>
        ) : null}
        <div className={styles.section}>
          <div className={styles.infoGrid}>
            <div>
              <div className={styles.infoLabel}>策略名称</div>
              <div className={styles.infoValue}>{strategy.name}</div>
            </div>
            <div>
              <div className={styles.infoLabel}>标的</div>
              <div className={styles.infoValue}>{strategy.symbol}</div>
            </div>
            <div>
              <div className={styles.infoLabel}>状态</div>
              <div className={styles.infoValue}>{statusBadge(strategy.status)}</div>
            </div>
            <div>
              <div className={styles.infoLabel}>年化收益</div>
              <div className={styles.infoValue}>{formatNumber(strategy.returnRate * 100)}%</div>
            </div>
          </div>
          {strategy.description ? (
            <div className={styles.description}>{strategy.description}</div>
          ) : null}
        </div>
        {renderSchedule(strategy)}
        {renderParameters(strategy)}
      </PanelCard>
      <PanelCard title="实时指标与绩效" subtitle="监控最新指标及成交记录">
        <div className={styles.section}>
          <div className={styles.sectionHeaderRow}>
            <span>实时指标</span>
            {metrics?.updatedAt ? (
              <span className={styles.muted}>更新于 {formatDateTime(metrics.updatedAt)}</span>
            ) : null}
          </div>
          {renderMetrics(metrics)}
        </div>
        <div className={styles.section}>
          <div className={styles.sectionHeaderRow}>
            <span>绩效摘要</span>
            {performance?.updatedAt ? (
              <span className={styles.muted}>统计时间 {formatDateTime(performance.updatedAt)}</span>
            ) : null}
          </div>
          {renderPerformanceSummary(performance)}
        </div>
        <div className={styles.section}>
          <div className={styles.sectionHeaderRow}>
            <span>最近订单</span>
            <span className={styles.muted}>
              共 {performance?.totalOrders ?? 0} 笔 · 当前页 {performance?.page ?? 1}
            </span>
          </div>
          {renderOrders(performance)}
        </div>
      </PanelCard>
    </div>
  );
}

export default StrategyDetailPanel;
