import { useCallback, useEffect, useMemo, useState } from 'react';
import type {
  StrategyFallbackMode,
  StrategyItem,
  StrategyMetricsSnapshot,
  StrategyPerformanceSnapshot
} from '@features/dashboard/types';
import { useAppDispatch } from '@store/hooks';
import { loadStrategyMetrics, loadStrategyPerformance } from '@store/thunks/strategies';
import styles from './StrategyDetailPanel.module.css';

type DetailTab = 'summary' | 'risk' | 'orders' | 'visual' | 'candles' | 'calendar';

type MetricValue = number | string | null | undefined;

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

const PERIOD_OPTIONS: Array<{ label: string; value: string }> = [
  { label: '1 Day', value: 'day' },
  { label: '1 Week', value: '7d' },
  { label: '1 Month', value: '30d' },
  { label: '3 Months', value: '90d' },
  { label: '6 Months', value: '180d' },
  { label: '1 Year', value: 'year' },
  { label: 'All', value: 'all' }
];

const KPI_CONFIG: Array<{
  label: string;
  keys: string[];
  format?: 'currency' | 'percent' | 'number' | 'duration';
}> = [
  { label: 'PnL', keys: ['total_pnl', 'pnl', 'net_pnl'], format: 'currency' },
  { label: 'Win Rate', keys: ['win_rate', 'winRate'], format: 'percent' },
  { label: 'Max Drawdown', keys: ['max_drawdown', 'drawdown_max'], format: 'currency' },
  { label: 'Sharpe', keys: ['sharpe', 'sharpe_ratio'], format: 'number' },
  { label: 'Trades', keys: ['trade_count', 'trades'], format: 'number' },
  { label: 'Avg Duration', keys: ['avg_trade_duration', 'avg_duration_seconds'], format: 'duration' }
];

const formatNumber = (value: MetricValue, fractionDigits = 2): string => {
  if (value === null || value === undefined) {
    return '—';
  }
  if (typeof value === 'number') {
    if (!Number.isFinite(value)) {
      return value.toString();
    }
    return new Intl.NumberFormat('en-US', {
      maximumFractionDigits: fractionDigits,
      minimumFractionDigits: 0
    }).format(value);
  }
  const parsed = Number(value);
  if (Number.isFinite(parsed)) {
    return formatNumber(parsed, fractionDigits);
  }
  return String(value);
};

const formatCurrency = (value: MetricValue): string => {
  if (value === null || value === undefined) {
    return '$0.00';
  }
  if (typeof value === 'string') {
    const parsed = Number(value);
    if (Number.isFinite(parsed)) {
      return formatCurrency(parsed);
    }
    return value;
  }
  if (!Number.isFinite(value)) {
    return value.toString();
  }
  return new Intl.NumberFormat('en-US', {
    style: 'currency',
    currency: 'USD',
    minimumFractionDigits: 2,
    maximumFractionDigits: 2
  }).format(value);
};

const formatPercent = (value: MetricValue): string => {
  if (value === null || value === undefined) {
    return '0%';
  }
  if (typeof value === 'string') {
    const parsed = Number(value);
    if (Number.isFinite(parsed)) {
      return formatPercent(parsed);
    }
    return value;
  }
  return `${(value * 100).toFixed(2)}%`;
};

const formatDuration = (value: MetricValue): string => {
  if (value === null || value === undefined) {
    return '—';
  }
  const parsed = typeof value === 'string' ? Number(value) : value;
  if (!Number.isFinite(parsed)) {
    return String(value);
  }
  if (parsed <= 0) {
    return '0 秒';
  }
  const hours = Math.floor(parsed / 3600);
  const minutes = Math.floor((parsed % 3600) / 60);
  const seconds = Math.floor(parsed % 60);
  const parts: string[] = [];
  if (hours) {
    parts.push(`${hours} 小时`);
  }
  if (minutes) {
    parts.push(`${minutes} 分钟`);
  }
  if (seconds || !parts.length) {
    parts.push(`${seconds} 秒`);
  }
  return parts.join(' ');
};

const formatTimestamp = (value: string | null | undefined): string => {
  if (!value) {
    return '—';
  }
  try {
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) {
      return value;
    }
    return date.toLocaleString('zh-CN', { hour12: false });
  } catch (error) {
    return value;
  }
};

const resolveMetricValue = (
  summary: Record<string, number | string | null>,
  keys: string[]
): MetricValue => {
  for (const key of keys) {
    if (key in summary) {
      return summary[key];
    }
  }
  return null;
};

const statusBadge = (status: StrategyItem['status']) => {
  switch (status) {
    case 'running':
      return <span className={`${styles.badge} ${styles.statusRunning}`}>运行中</span>;
    case 'error':
      return <span className={`${styles.badge} ${styles.statusError}`}>异常</span>;
    case 'starting':
      return <span className={`${styles.badge} ${styles.statusStarting}`}>启动中</span>;
    case 'stopped':
    default:
      return <span className={`${styles.badge} ${styles.statusStopped}`}>已停止</span>;
  }
};

const useMergedRuntimeMetrics = (
  metrics: StrategyMetricsSnapshot | null,
  performance: StrategyPerformanceSnapshot | null
): Array<[string, MetricValue]> => {
  return useMemo(() => {
    const merged: Record<string, MetricValue> = {};
    if (performance?.realtime) {
      for (const [key, value] of Object.entries(performance.realtime)) {
        merged[key] = value;
      }
    }
    if (metrics?.metrics) {
      for (const [key, value] of Object.entries(metrics.metrics)) {
        merged[key] = value;
      }
    }
    return Object.entries(merged).sort(([a], [b]) => a.localeCompare(b));
  }, [metrics, performance]);
};

function StrategyDetailPanel({ strategy, metrics, performance, fallbackMode }: StrategyDetailPanelProps) {
  const dispatch = useAppDispatch();
  const [activeTab, setActiveTab] = useState<DetailTab>('summary');
  const [selectedPeriod, setSelectedPeriod] = useState<string>('day');

  useEffect(() => {
    setSelectedPeriod('day');
    setActiveTab('summary');
  }, [strategy?.id]);

  useEffect(() => {
    if (!strategy?.id) {
      return;
    }
    void dispatch(
      loadStrategyPerformance({
        strategyId: strategy.id,
        period: selectedPeriod,
        page: 1,
        pageSize: 50
      })
    );
  }, [dispatch, strategy?.id, selectedPeriod]);

  const handleRefreshMetrics = useCallback(() => {
    if (!strategy?.id) {
      return;
    }
    void dispatch(loadStrategyMetrics({ strategyId: strategy.id }));
  }, [dispatch, strategy?.id]);

  const runtimeMetrics = useMergedRuntimeMetrics(metrics, performance);

  const performanceSummary = useMemo(
    () => performance?.summary ?? {},
    [performance?.summary]
  );

  const lastTriggered = useMemo(() => {
    if (!performance?.orders?.length) {
      return strategy?.lastUpdatedAt ?? null;
    }
    return performance.orders[0]?.timestamp ?? strategy?.lastUpdatedAt ?? null;
  }, [performance, strategy?.lastUpdatedAt]);

  const summaryCards = useMemo(
    () =>
      KPI_CONFIG.map((item) => {
        const raw = resolveMetricValue(performanceSummary, item.keys);
        if (item.format === 'currency') {
          return { label: item.label, value: formatCurrency(raw) };
        }
        if (item.format === 'percent') {
          return { label: item.label, value: formatPercent(raw) };
        }
        if (item.format === 'duration') {
          return { label: item.label, value: formatDuration(raw) };
        }
        return { label: item.label, value: formatNumber(raw) };
      }),
    [performanceSummary]
  );

  if (!strategy) {
    return (
      <div className={styles.emptyState}>
        <div className={styles.emptyCard}>请在左侧列表中选择一个策略以查看详情。</div>
      </div>
    );
  }

  const scheduleWindows = strategy.schedule?.windows ?? [];
  const scheduleTimezone = strategy.schedule?.timezone ?? '本地时区';

  const parameterList = strategy.parameters ?? [];

  return (
    <div className={styles.panel}>
      <header className={styles.panelHeader}>
        <div className={styles.headerMeta}>
          <div className={styles.titleRow}>
            <h2 className={styles.panelTitle}>Strategy Details - {strategy.name}</h2>
            <div className={styles.badgeGroup}>
              <span className={styles.modeBadge}>{modeLabel[strategy.mode] ?? strategy.mode}</span>
              {statusBadge(strategy.status)}
            </div>
          </div>
          <div className={styles.metaGrid}>
            <div className={styles.metaItem}>
              <span className={styles.metaLabel}>Type</span>
              <span className={styles.metaValue}>{strategy.templateId ?? '—'}</span>
            </div>
            <div className={styles.metaItem}>
              <span className={styles.metaLabel}>Total Triggers</span>
              <span className={styles.metaValue}>
                {formatNumber(resolveMetricValue(performanceSummary, ['trigger_count', 'total_triggers']), 0)}
              </span>
            </div>
            <div className={styles.metaItem}>
              <span className={styles.metaLabel}>Last Triggered</span>
              <span className={styles.metaValue}>{formatTimestamp(lastTriggered)}</span>
            </div>
          </div>
        </div>
        <div className={styles.rangeSelector}>
          <label className={styles.metaLabel} htmlFor="strategy-detail-period">
            Interval
          </label>
          <select
            id="strategy-detail-period"
            className={styles.rangeSelect}
            value={selectedPeriod}
            onChange={(event) => setSelectedPeriod(event.target.value)}
          >
            {PERIOD_OPTIONS.map((option) => (
              <option key={option.value} value={option.value}>
                {option.label}
              </option>
            ))}
          </select>
        </div>
      </header>

      <div className={styles.kpiGrid}>
        {summaryCards.map((card) => (
          <div key={card.label} className={styles.kpiCard}>
            <span className={styles.kpiLabel}>{card.label}</span>
            <span className={styles.kpiValue}>{card.value}</span>
          </div>
        ))}
      </div>

      <div className={styles.performanceMeta}>
        <span>数据来源：{performance?.updatedAt ? '实时统计' : '—'}</span>
        <span>更新时间：{formatTimestamp(performance?.updatedAt ?? metrics?.updatedAt)}</span>
      </div>

      {fallbackMode === 'http-polling' ? (
        <div className={styles.notice}>已进入 HTTP 轮询模式，数据刷新频率可能降低。</div>
      ) : null}

      <nav className={styles.tabNav}>
        <button
          type="button"
          className={activeTab === 'summary' ? styles.activeTab : styles.tabButton}
          onClick={() => setActiveTab('summary')}
        >
          Summary
        </button>
        <button
          type="button"
          className={activeTab === 'risk' ? styles.activeTab : styles.tabButton}
          onClick={() => setActiveTab('risk')}
        >
          Risk Control Settings
        </button>
        <button
          type="button"
          className={activeTab === 'orders' ? styles.activeTab : styles.tabButton}
          onClick={() => setActiveTab('orders')}
        >
          Orders &amp; PnL
        </button>
        <button
          type="button"
          className={activeTab === 'visual' ? styles.activeTab : styles.tabButton}
          onClick={() => setActiveTab('visual')}
        >
          Visual Metrics
        </button>
        <button
          type="button"
          className={activeTab === 'candles' ? styles.activeTab : styles.tabButton}
          onClick={() => setActiveTab('candles')}
        >
          Strategy Candles
        </button>
        <button
          type="button"
          className={activeTab === 'calendar' ? styles.activeTab : styles.tabButton}
          onClick={() => setActiveTab('calendar')}
        >
          PnL Calendar
        </button>
      </nav>

      <section className={styles.tabPanel}>
        {activeTab === 'summary' ? (
          <div className={styles.summaryGrid}>
            <div className={styles.summaryColumn}>
              <div className={styles.sectionCard}>
                <div className={styles.sectionHeader}>Strategy Overview</div>
                <div className={styles.detailGrid}>
                  <div>
                    <div className={styles.detailLabel}>Primary Symbol</div>
                    <div className={styles.detailValue}>{strategy.symbol}</div>
                  </div>
                  <div>
                    <div className={styles.detailLabel}>Schedule</div>
                    <div className={styles.detailValue}>
                      {scheduleWindows.length
                        ? `${scheduleWindows[0]!.start} → ${scheduleWindows[0]!.end}`
                        : '默认全天'}
                    </div>
                  </div>
                  <div>
                    <div className={styles.detailLabel}>Timezone</div>
                    <div className={styles.detailValue}>{scheduleTimezone}</div>
                  </div>
                  <div>
                    <div className={styles.detailLabel}>Key Behaviors</div>
                    <div className={styles.detailValue}>{strategy.description ?? '暂无描述'}</div>
                  </div>
                </div>
                {scheduleWindows.length > 1 ? (
                  <div className={styles.scheduleList}>
                    {scheduleWindows.slice(1).map((window) => (
                      <span key={`${window.start}-${window.end}`} className={styles.scheduleBadge}>
                        {window.start} → {window.end}
                      </span>
                    ))}
                  </div>
                ) : null}
              </div>

              <div className={styles.sectionCard}>
                <div className={styles.sectionHeader}>Strategy Parameters</div>
                {parameterList.length ? (
                  <div className={styles.parameterList}>
                    {parameterList.map((parameter) => (
                      <div key={parameter.name} className={styles.parameterRow}>
                        <div className={styles.parameterName}>{parameter.label ?? parameter.name}</div>
                        <div className={styles.parameterValue}>
                          {typeof parameter.value === 'number' || typeof parameter.value === 'string'
                            ? parameter.value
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
                ) : (
                  <div className={styles.emptyBody}>尚未配置参数。</div>
                )}
              </div>

              <div className={styles.sectionCard}>
                <div className={styles.sectionHeader}>Data Subscription</div>
                <div className={styles.detailGrid}>
                  <div>
                    <div className={styles.detailLabel}>Source</div>
                    <div className={styles.detailValue}>{strategy.templateId ?? '—'}</div>
                  </div>
                  <div>
                    <div className={styles.detailLabel}>Push Mode</div>
                    <div className={styles.detailValue}>实时推送</div>
                  </div>
                </div>
              </div>

              <div className={styles.sectionCard}>
                <div className={styles.sectionHeader}>Position Timing Controls</div>
                <div className={styles.detailGrid}>
                  <div>
                    <div className={styles.detailLabel}>Stop Loss</div>
                    <div className={styles.detailValue}>未配置</div>
                  </div>
                  <div>
                    <div className={styles.detailLabel}>Take Profit</div>
                    <div className={styles.detailValue}>未配置</div>
                  </div>
                </div>
              </div>
            </div>
            <aside className={styles.runtimeCard}>
              <div className={styles.runtimeHeader}>
                <div>
                  <div className={styles.sectionHeader}>Runtime Metrics</div>
                  <div className={styles.runtimeSubtext}>
                    接收中：{formatNumber(resolveMetricValue(performanceSummary, ['receiving', 'status_receiving']), 0)}
                  </div>
                </div>
                <button type="button" className={styles.refreshButton} onClick={handleRefreshMetrics}>
                  Refresh
                </button>
              </div>
              <div className={styles.runtimeList}>
                {runtimeMetrics.length ? (
                  runtimeMetrics.map(([key, value]) => (
                    <div key={key} className={styles.runtimeItem}>
                      <span>{key}</span>
                      <span>{formatNumber(value)}</span>
                    </div>
                  ))
                ) : (
                  <div className={styles.emptyBody}>暂无实时指标。</div>
                )}
              </div>
            </aside>
          </div>
        ) : null}

        {activeTab === 'risk' ? (
          <div className={styles.formGrid}>
            <div className={styles.formRow}>
              <label htmlFor="risk-max-position">Max Position Count</label>
              <input id="risk-max-position" type="number" placeholder="Unlimited" disabled />
              <span className={styles.formHint}>当前版本暂未开放风险控制设置。</span>
            </div>
            <div className={styles.formRow}>
              <label htmlFor="risk-loss-time">Unrealized loss duration threshold (seconds)</label>
              <input id="risk-loss-time" type="number" placeholder="e.g., 300" disabled />
            </div>
            <div className={styles.formRow}>
              <label htmlFor="risk-loss-threshold">Unrealized loss threshold</label>
              <input id="risk-loss-threshold" type="number" placeholder="<= 0" disabled />
            </div>
            <div className={styles.formRow}>
              <label>Notifications</label>
              <div className={styles.toggleRow}>
                <input id="risk-notify" type="checkbox" disabled />
                <label htmlFor="risk-notify">Send alerts for critical risk signals</label>
              </div>
            </div>
            <div className={styles.formActions}>
              <button type="button" disabled>
                Reset
              </button>
              <button type="button" disabled>
                Save Settings
              </button>
            </div>
            <div className={styles.formHint}>风险设置将在后续迭代中支持策略级自定义。</div>
          </div>
        ) : null}

        {activeTab === 'orders' ? (
          <div className={styles.ordersSection}>
            <div className={styles.ordersMeta}>
              <span>
                共 {performance?.totalOrders ?? performance?.orders.length ?? 0} 条 · 当前页{' '}
                {performance?.page ?? 1}
              </span>
              <span>每页 {performance?.pageSize ?? performance?.orders.length ?? 0} 条</span>
            </div>
            <div className={styles.tableWrapper}>
              <table className={styles.table}>
                <thead>
                  <tr>
                    <th>ID</th>
                    <th>Symbol</th>
                    <th>Action</th>
                    <th>Qty</th>
                    <th>Price</th>
                    <th>Status</th>
                    <th>Created At</th>
                    <th>PnL</th>
                    <th>Commission</th>
                    <th>Source</th>
                    <th>Actions</th>
                  </tr>
                </thead>
                <tbody>
                  {performance?.orders.length ? (
                    performance.orders.map((order) => (
                      <tr key={order.id}>
                        <td>{order.id}</td>
                        <td>{strategy.symbol}</td>
                        <td>{order.side}</td>
                        <td>{formatNumber(order.quantity, 4)}</td>
                        <td>{formatNumber(order.price, 4)}</td>
                        <td>Filled</td>
                        <td>{formatTimestamp(order.timestamp)}</td>
                        <td className={order.pnl && order.pnl < 0 ? styles.valueNegative : styles.valuePositive}>
                          {order.pnl === null || order.pnl === undefined
                            ? '—'
                            : formatCurrency(order.pnl)}
                        </td>
                        <td>—</td>
                        <td>{order.metadata?.source ? String(order.metadata.source) : '—'}</td>
                        <td>—</td>
                      </tr>
                    ))
                  ) : (
                    <tr>
                      <td colSpan={11} className={styles.emptyBody}>
                        暂无成交记录。
                      </td>
                    </tr>
                  )}
                </tbody>
              </table>
            </div>
          </div>
        ) : null}

        {activeTab === 'visual' ? (
          <div className={styles.chartGrid}>
            {['Cumulative PnL', 'Drawdown', 'PnL Distribution', 'Win/Loss Ratio'].map((title) => (
              <div key={title} className={styles.chartCard}>
                <div className={styles.chartHeader}>{title}</div>
                <div className={styles.chartPlaceholder}>图表功能开发中。</div>
              </div>
            ))}
          </div>
        ) : null}

        {activeTab === 'candles' ? (
          <div className={styles.candlesSection}>
            <div className={styles.candlesControls}>
              <label htmlFor="candles-interval">Interval</label>
              <select id="candles-interval" disabled>
                <option>5 minutes</option>
              </select>
              <div className={styles.toggleRow}>
                <input id="candles-dom" type="checkbox" checked disabled />
                <label htmlFor="candles-dom">DOM</label>
              </div>
              <div className={styles.toggleRow}>
                <input id="candles-trend" type="checkbox" checked disabled />
                <label htmlFor="candles-trend">Trend Scope</label>
              </div>
            </div>
            <div className={styles.chartPlaceholderLarge}>策略蜡烛图展示将在后续版本上线。</div>
          </div>
        ) : null}

        {activeTab === 'calendar' ? (
          <div className={styles.calendarPlaceholder}>PnL Calendar 功能即将上线，敬请期待。</div>
        ) : null}
      </section>
    </div>
  );
}

export default StrategyDetailPanel;
