import { useCallback, useMemo, useState } from 'react';
import Modal from '../../../components/modals/Modal';
import styles from './StrategyPerformanceModal.module.css';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import { loadStrategyPerformanceOrders } from '@store/thunks/strategies';
import { fetchStrategiesPerformanceEvaluate } from '@services/strategyApi';
import type { StrategyItem, StrategyOrderItem } from '@features/dashboard/types';
import { buildZonedDate, formatDateKey, getLocalTimezone, getZonedDateParts } from '../utils/dateAggregation';

interface StrategyPerformanceModalProps {
  open: boolean;
  onClose: () => void;
  anchorStrategy?: StrategyItem | null;
}

type ViewMode = 'table' | 'chart';
type MetricKey = 'pnl' | 'commission' | 'trades' | 'winRate' | 'maxDrawdown' | 'sharpe' | 'avgDurationSeconds';
type ChartGroupId = 'ability' | 'risk' | 'activity';

interface AggregatedMetrics {
  id: string;
  name: string;
  symbol: string;
  pnl: number;
  commission: number;
  trades: number;
  winRate: number;
  maxDrawdown: number;
  sharpe: number;
  avgDurationSeconds: number | null;
}

const toIsoDate = (d: Date | string, timezone: string) => formatDateKey(d, timezone);

const orderPnl = (o: StrategyOrderItem): number => {
  const v = o.realizedPnl ?? o.pnl ?? null;
  return typeof v === 'number' && Number.isFinite(v) ? v : 0;
};

const orderCommission = (o: StrategyOrderItem): number => {
  const v = o.commission ?? null;
  return typeof v === 'number' && Number.isFinite(v) ? v : 0;
};

const aggregateMetricsFromOrders = (orders: StrategyOrderItem[]): Omit<AggregatedMetrics, 'id' | 'name' | 'symbol'> => {
  const byTime = [...orders].sort((a, b) => {
    const ta = (a.executedAt ?? a.timestamp ?? '') as string;
    const tb = (b.executedAt ?? b.timestamp ?? '') as string;
    return ta.localeCompare(tb);
  });
  let pnlSum = 0;
  let commissionSum = 0;
  let wins = 0;
  const returns: number[] = [];
  let peak = 0;
  let trough = 0;
  let maxDd = 0;
  let prevTs: number | null = null;
  let durationSum = 0;
  let durationCount = 0;
  byTime.forEach((o) => {
    const pnl = orderPnl(o);
    pnlSum += pnl;
    commissionSum += orderCommission(o);
    if (pnl > 0) wins += 1;
    returns.push(pnl);
    const equity = pnlSum;
    if (equity > peak) {
      peak = equity;
      trough = equity;
    } else if (equity < trough) {
      trough = equity;
      maxDd = Math.max(maxDd, peak - trough);
    }
    const tsStr = (o.executedAt ?? o.timestamp ?? null) as string | null;
    const ts = tsStr ? Date.parse(tsStr) : null;
    if (prevTs !== null && ts !== null) {
      durationSum += Math.max(0, (ts - prevTs) / 1000);
      durationCount += 1;
    }
    prevTs = ts;
  });
  const trades = orders.length;
  const winRate = trades ? wins / trades : 0;
  const mean = returns.length ? returns.reduce((a, b) => a + b, 0) / returns.length : 0;
  const variance = returns.length
    ? returns.reduce((acc, r) => acc + (r - mean) * (r - mean), 0) / returns.length
    : 0;
  const std = Math.sqrt(Math.max(variance, 0));
  const sharpe = std > 0 ? mean / std : 0;
  const avgDurationSeconds = durationCount ? Math.round(durationSum / durationCount) : null;
  return {
    pnl: pnlSum,
    commission: commissionSum,
    trades,
    winRate,
    maxDrawdown: Math.round(maxDd * 100) / 100,
    sharpe: Math.round(sharpe * 100) / 100,
    avgDurationSeconds
  };
};

const formatDuration = (value: number | null | undefined): string => {
  if (value === null || value === undefined) {
    return '—';
  }
  const parsed = typeof value === 'string' ? Number(value) : value;
  if (!Number.isFinite(parsed as number)) {
    return String(value);
  }
  const v = parsed as number;
  if (v <= 0) {
    return '0 秒';
  }
  const hours = Math.floor(v / 3600);
  const minutes = Math.floor((v % 3600) / 60);
  const seconds = Math.floor(v % 60);
  const parts: string[] = [];
  if (hours) parts.push(`${hours} 小时`);
  if (minutes) parts.push(`${minutes} 分钟`);
  if (seconds || !parts.length) parts.push(`${seconds} 秒`);
  return parts.join(' ');
};

export default function StrategyPerformanceModal({ open, onClose, anchorStrategy }: StrategyPerformanceModalProps) {
  const dispatch = useAppDispatch();
  const strategies = useAppSelector((s) => s.strategies.items);
  const authToken = useAppSelector((s) => s.auth.token);
  const localTimezone = useMemo(() => getLocalTimezone(), []);
  const [startDate, setStartDate] = useState<string>(() => toIsoDate(new Date(), localTimezone));
  const [endDate, setEndDate] = useState<string>(() => toIsoDate(new Date(), localTimezone));
  const [view, setView] = useState<ViewMode>('table');
  const [metrics, setMetrics] = useState<Record<string, AggregatedMetrics>>({});
  const [loading, setLoading] = useState<boolean>(false);
  const [sortKey, setSortKey] = useState<keyof AggregatedMetrics>('pnl');
  const [sortDir, setSortDir] = useState<'asc' | 'desc'>('desc');
  const [chartKey, setChartKey] = useState<MetricKey>('pnl');
  const [chartType, setChartType] = useState<'bar' | 'line'>('bar');
  const [chartGroup, setChartGroup] = useState<ChartGroupId>('ability');

  const anchorId = anchorStrategy?.id ?? null;

  const visibleStrategies = useMemo(() => {
    if (anchorId) {
      const anchor = strategies.find((s) => s.id === anchorId);
      if (!anchor) return strategies;
      return strategies;
    }
    return strategies;
  }, [strategies, anchorId]);

  const handleQuick = useCallback((preset: string) => {
    const nowParts = getZonedDateParts(new Date(), localTimezone);
    const now = buildZonedDate(
      { year: nowParts.year, month: nowParts.month - 1, date: nowParts.day },
      localTimezone
    );
    const addDays = (value: Date, days: number) => new Date(value.getTime() + days * 24 * 60 * 60 * 1000);
    let s = now;
    let e = now;
    switch (preset) {
      case 'this-day':
        s = now;
        e = now;
        break;
      case 'this-week':
        {
          const weekday = new Date(Date.UTC(nowParts.year, nowParts.month - 1, nowParts.day)).getUTCDay();
          const offset = weekday === 0 ? -6 : 1 - weekday;
          s = addDays(now, offset);
          e = now;
        }
        break;
      case 'this-month':
        s = buildZonedDate({ year: nowParts.year, month: nowParts.month - 1, date: 1 }, localTimezone);
        e = now;
        break;
      case 'this-year':
        s = buildZonedDate({ year: nowParts.year, month: 0, date: 1 }, localTimezone);
        e = now;
        break;
      case 'one-week':
        s = addDays(now, -7);
        break;
      case 'one-month':
        {
          const temp = new Date(now);
          temp.setUTCMonth(temp.getUTCMonth() - 1);
          s = temp;
        }
        break;
      case 'to-this-day':
        s = buildZonedDate({ year: 2000, month: 0, date: 1 }, localTimezone);
        e = now;
        break;
      default:
        break;
    }
    setStartDate(toIsoDate(s, localTimezone));
    setEndDate(toIsoDate(e, localTimezone));
  }, [localTimezone]);

  const evaluate = useCallback(async () => {
    setLoading(true);
    try {
      const ids = visibleStrategies.map((s) => s.id);
      const payload = await fetchStrategiesPerformanceEvaluate(
        authToken as string,
        {
          startDate: `${startDate}T00:00:00Z`,
          endDate: `${endDate}T23:59:59Z`,
          strategyIds: ids as Array<string | number>
        }
      );
      const next: Record<string, AggregatedMetrics> = {};
      for (const entry of payload.strategies || []) {
        const id = String(entry.id ?? entry.strategy_id ?? '');
        const s = strategies.find((x) => String(x.id) === id);
        const name = s?.name ?? (entry.name ?? id);
        const symbol = s?.symbol ?? (entry.symbol ?? '');
        const summary = entry.summary || {};
        const toNum = (v: any): number => (typeof v === 'number' && Number.isFinite(v) ? v : 0);
        next[id] = {
          id,
          name,
          symbol,
          pnl: toNum(summary.total_pnl),
          commission: toNum(summary.commission_total ?? summary.total_commission),
          trades: toNum(summary.trade_count),
          winRate: toNum(summary.win_rate),
          maxDrawdown: toNum(summary.max_drawdown),
          sharpe: toNum(summary.sharpe_ratio ?? summary.sharpe),
          avgDurationSeconds: typeof summary.avg_trade_duration_seconds === 'number' ? summary.avg_trade_duration_seconds : null
        } as AggregatedMetrics;
      }
      setMetrics(next);
    } catch (e) {
      const next: Record<string, AggregatedMetrics> = {};
      for (const s of visibleStrategies) {
        next[s.id] = {
          id: s.id,
          name: s.name,
          symbol: s.symbol,
          pnl: 0,
          commission: 0,
          trades: 0,
          winRate: 0,
          maxDrawdown: 0,
          sharpe: 0,
          avgDurationSeconds: null
        };
      }
      setMetrics(next);
    }
    setLoading(false);
  }, [visibleStrategies, startDate, endDate, strategies, authToken]);

  const rows = useMemo(() => {
    const list = Object.values(metrics);
    const sorted = list.sort((a, b) => {
      const va = a[sortKey] ?? 0;
      const vb = b[sortKey] ?? 0;
      const na = typeof va === 'number' ? va : 0;
      const nb = typeof vb === 'number' ? vb : 0;
      return sortDir === 'asc' ? na - nb : nb - na;
    });
    return sorted;
  }, [metrics, sortKey, sortDir]);

  const columnMax = useMemo(() => {
    const values = Object.values(metrics);
    const pick = (k: keyof AggregatedMetrics) => Math.max(...values.map((m) => {
      const v = m[k];
      return typeof v === 'number' ? v : 0;
    }), 0);
    return {
      pnl: pick('pnl'),
      commission: pick('commission'),
      winRate: pick('winRate'),
      maxDrawdown: pick('maxDrawdown'),
      sharpe: pick('sharpe'),
      trades: pick('trades'),
      avgDurationSeconds: pick('avgDurationSeconds'),
    } as Record<keyof AggregatedMetrics, number>;
  }, [metrics]);

  const maxForChart = useMemo(() => {
    const list = Object.values(metrics);
    const values = list.map((m) => (typeof m[chartKey] === 'number' ? (m[chartKey] as number) : 0));
    return Math.max(...values, 0);
  }, [metrics, chartKey]);

  const minForChart = useMemo(() => {
    const list = Object.values(metrics);
    const values = list.map((m) => (typeof m[chartKey] === 'number' ? (m[chartKey] as number) : 0));
    return Math.min(...values, 0);
  }, [metrics, chartKey]);

  const metricLabels: Record<MetricKey, string> = useMemo(() => ({
    pnl: '收益',
    commission: '佣金',
    trades: '交易次数',
    winRate: '胜率',
    maxDrawdown: '最大回撤',
    sharpe: '夏普',
    avgDurationSeconds: '平均持续时长'
  }), []);

  const CHART_GROUPS: Array<{ id: ChartGroupId; title: string; keys: MetricKey[] }> = useMemo(() => ([
    { id: 'ability', title: '收益能力', keys: ['pnl', 'sharpe', 'winRate'] },
    { id: 'risk', title: '风险', keys: ['maxDrawdown', 'commission'] },
    { id: 'activity', title: '活跃度', keys: ['trades', 'avgDurationSeconds'] }
  ]), []);

  const currentGroup = useMemo(() => CHART_GROUPS.find((g) => g.id === chartGroup) ?? CHART_GROUPS[0], [CHART_GROUPS, chartGroup]);

  const groupStats = useMemo(() => {
    const values = Object.values(metrics);
    const maxByKey: Record<MetricKey, number> = {
      pnl: 0,
      commission: 0,
      trades: 0,
      winRate: 0,
      maxDrawdown: 0,
      sharpe: 0,
      avgDurationSeconds: 0
    };
    const minByKey: Record<MetricKey, number> = {
      pnl: 0,
      commission: 0,
      trades: 0,
      winRate: 0,
      maxDrawdown: 0,
      sharpe: 0,
      avgDurationSeconds: 0
    };
    for (const key of currentGroup.keys) {
      const arr = values.map((m) => (typeof m[key] === 'number' ? (m[key] as number) : 0));
      maxByKey[key] = Math.max(...arr, 0);
      minByKey[key] = Math.min(...arr, 0);
    }
    return { maxByKey, minByKey } as const;
  }, [metrics, currentGroup]);

  return (
    <Modal open={open} onClose={onClose} title="策略绩效对比" variant="frameless">
      <div className={styles.container}>
        <div className={styles.header}>
          <div className={styles.title}>日期范围与评估</div>
          <div className={styles.toolbar}>
            <div className={styles.dateInputs}>
              <input type="date" value={startDate} onChange={(e) => setStartDate(e.target.value)} />
              <span>—</span>
              <input type="date" value={endDate} onChange={(e) => setEndDate(e.target.value)} />
            </div>
            <div className={styles.quickButtons}>
              <button className={styles.button} onClick={() => handleQuick('this-day')}>This Day</button>
              <button className={styles.button} onClick={() => handleQuick('this-week')}>This Week</button>
              <button className={styles.button} onClick={() => handleQuick('this-month')}>This Month</button>
              <button className={styles.button} onClick={() => handleQuick('this-year')}>This Year</button>
              <button className={styles.button} onClick={() => handleQuick('one-week')}>One Week</button>
              <button className={styles.button} onClick={() => handleQuick('one-month')}>One Month</button>
              <button className={styles.button} onClick={() => handleQuick('to-this-day')}>To This Day</button>
            </div>
            <button className={`${styles.button} ${styles.buttonPrimary}`} onClick={evaluate} disabled={loading}>评估</button>
            <div className={styles.views}>
              <button className={`${styles.viewTab} ${view === 'table' ? styles.viewActive : ''}`} onClick={() => setView('table')}>表格</button>
              <button className={`${styles.viewTab} ${view === 'chart' ? styles.viewActive : ''}`} onClick={() => setView('chart')}>图表</button>
            </div>
          </div>
        </div>
        <div className={styles.content}>
          {view === 'table' ? (
            <table className={styles.table}>
              <thead>
                <tr>
                  <th className={styles.th}>策略</th>
                  <th className={styles.th} onClick={() => setSortKey('pnl')}>PnL</th>
                  <th className={styles.th} onClick={() => setSortKey('commission')}>Commission</th>
                  <th className={styles.th} onClick={() => setSortKey('winRate')}>Win Rate</th>
                  <th className={styles.th} onClick={() => setSortKey('maxDrawdown')}>Max DD</th>
                  <th className={styles.th} onClick={() => setSortKey('sharpe')}>Sharpe</th>
                  <th className={styles.th} onClick={() => setSortKey('trades')}>Trades</th>
                  <th className={styles.th} onClick={() => setSortKey('avgDurationSeconds')}>Avg Duration</th>
                  <th className={styles.th}>
                    <button className={styles.button} onClick={() => setSortDir((d) => (d === 'asc' ? 'desc' : 'asc'))}>
                      {sortDir === 'asc' ? '升序' : '降序'}
                    </button>
                  </th>
                </tr>
              </thead>
              <tbody>
                {rows.map((m) => (
                  <tr key={m.id}>
                    <td className={styles.td}>{m.name} / {m.symbol}</td>
                    <td className={`${styles.td} ${m.pnl === columnMax.pnl ? styles.maxCell : ''}`}>{m.pnl.toFixed(2)}</td>
                    <td className={`${styles.td} ${m.commission === columnMax.commission ? styles.maxCell : ''}`}>{m.commission.toFixed(2)}</td>
                    <td className={`${styles.td} ${m.winRate === columnMax.winRate ? styles.maxCell : ''}`}>{(m.winRate * 100).toFixed(1)}%</td>
                    <td className={`${styles.td} ${m.maxDrawdown === columnMax.maxDrawdown ? styles.maxCell : ''}`}>{m.maxDrawdown.toFixed(2)}</td>
                    <td className={`${styles.td} ${m.sharpe === columnMax.sharpe ? styles.maxCell : ''}`}>{m.sharpe.toFixed(2)}</td>
                    <td className={`${styles.td} ${m.trades === columnMax.trades ? styles.maxCell : ''}`}>{m.trades}</td>
                    <td className={`${styles.td} ${((m.avgDurationSeconds ?? 0) === columnMax.avgDurationSeconds) ? styles.maxCell : ''}`}>{formatDuration(m.avgDurationSeconds)}</td>
                    <td className={styles.td}></td>
                  </tr>
                ))}
              </tbody>
            </table>
          ) : (
            (() => {
              const items = rows;
              const width = 1024;
              const height = Math.max(320, 240);
              const padding = { left: 68, right: 180, top: 42, bottom: 54 };
              const innerWidth = width - padding.left - padding.right;
              const innerHeight = height - padding.top - padding.bottom;
              const maxAbs = Math.max(Math.abs(maxForChart), Math.abs(minForChart));
              const ticks = (() => {
                const base = chartType === 'bar'
                  ? [0, maxAbs * 0.25, maxAbs * 0.5, maxAbs * 0.75, maxAbs]
                  : [minForChart, minForChart + (maxForChart - minForChart) * 0.25, minForChart + (maxForChart - minForChart) * 0.5, minForChart + (maxForChart - minForChart) * 0.75, maxForChart];
                return base.map((v) => Math.round(v * 100) / 100);
              })();
              const formatValue = (v: number) => {
                if (chartKey === 'winRate') return `${(v * 100).toFixed(1)}%`;
                if (chartKey === 'avgDurationSeconds') {
                  const n = Math.round(v);
                  if (n <= 0) return '0秒';
                  const h = Math.floor(n / 3600);
                  const m = Math.floor((n % 3600) / 60);
                  const s = Math.floor(n % 60);
                  const parts: string[] = [];
                  if (h) parts.push(`${h}小时`);
                  if (m) parts.push(`${m}分钟`);
                  if (s || !parts.length) parts.push(`${s}秒`);
                  return parts.join(' ');
                }
                return String(v);
              };
              return (
                <div>
                  <div className={styles.chartHeader}>
                    <div className={styles.chartControls}>
                      <label className={styles.chartControlLabel}>分组</label>
                      <div className={styles.chartTypeTabs}>
                        {CHART_GROUPS.map((g) => (
                          <button key={g.id} className={`${styles.viewTab} ${chartGroup === g.id ? styles.viewActive : ''}`} onClick={() => setChartGroup(g.id)}>{g.title}</button>
                        ))}
                      </div>
                      <label className={styles.chartControlLabel}>类型</label>
                      <div className={styles.chartTypeTabs}>
                        <button className={`${styles.viewTab} ${chartType === 'bar' ? styles.viewActive : ''}`} onClick={() => setChartType('bar')}>柱状图</button>
                        <button className={`${styles.viewTab} ${chartType === 'line' ? styles.viewActive : ''}`} onClick={() => setChartType('line')}>折线图</button>
                      </div>
                    </div>
                    <div className={styles.legend}>
                      {currentGroup.keys.map((k, idx) => (
                        <div key={String(k)} className={styles.legendItem}>
                          <span className={styles.legendSwatch} style={{ backgroundColor: ['#2563eb', '#f97316', '#10b981', '#ef4444', '#7c3aed', '#0ea5e9'][idx % 6] }} />
                          <span className={styles.legendLabel}>{metricLabels[k as MetricKey]}</span>
                        </div>
                      ))}
                    </div>
                  </div>
                  <div className={styles.chartWrapper}>
                    <svg className={styles.chartCanvas} viewBox={`0 0 ${width} ${height}`}>
                      <rect x={padding.left} y={padding.top} width={innerWidth} height={innerHeight} rx={12} fill="rgba(241, 245, 249, 0.85)" />
                      {chartType === 'bar' ? (
                        (() => {
                          const seriesColors = ['#2563eb', '#f97316', '#10b981', '#ef4444', '#7c3aed', '#0ea5e9'];
                          const clusterGap = 18;
                          const seriesGap = 6;
                          const barWidth = Math.max(10, Math.floor((innerWidth / items.length - clusterGap) / currentGroup.keys.length) - seriesGap);
                          const xForIndex = (i: number) => padding.left + i * (innerWidth / items.length) + 8;
                          const scaleYForKey = (k: MetricKey) => {
                            const min = Math.min(0, groupStats.minByKey[k]);
                            const max = groupStats.maxByKey[k];
                            return (v: number) => {
                              const safeV = typeof v === 'number' ? v : 0;
                              if (max === min) return padding.top + innerHeight / 2;
                              const t = (safeV - min) / (max - min);
                              return padding.top + innerHeight - t * innerHeight;
                            };
                          };
                          return (
                            <g>
                              <line x1={padding.left} x2={padding.left + innerWidth} y1={padding.top + innerHeight} y2={padding.top + innerHeight} className={styles.axis} />
                              {currentGroup.keys.map((k, si) => {
                                const color = seriesColors[si % seriesColors.length];
                                const scaleY = scaleYForKey(k as MetricKey);
                                return (
                                  <g key={`bars-${String(k)}`}>
                                    {items.map((m, idx) => {
                                      const val = typeof m[k] === 'number' ? (m[k] as number) : 0;
                                      const cx = xForIndex(idx) + si * (barWidth + seriesGap);
                                      const y = scaleY(Math.max(val, 0));
                                      const y0 = scaleY(0);
                                      const h = Math.max(1, y0 - y);
                                      return (
                                        <g key={`bar-${m.id}-${String(k)}`}>
                                          <rect x={cx} y={y} width={barWidth} height={h} style={{ fill: color }} rx={4} />
                                          <text x={cx + barWidth / 2} y={y - 6} className={styles.valueText} textAnchor="middle">{formatValue(Math.round(val * 100) / 100)}</text>
                                        </g>
                                      );
                                    })}
                                  </g>
                                );
                              })}
                              {items.map((m, idx) => (
                                <text key={`x-${m.id}`} x={xForIndex(idx) + (currentGroup.keys.length * (barWidth + seriesGap)) / 2} y={padding.top + innerHeight + 18} className={styles.tickLabel} textAnchor="middle">{m.name}</text>
                              ))}
                            </g>
                          );
                        })()
                      ) : (
                        (() => {
                          const scaleX = (i: number) => padding.left + (items.length > 1 ? (innerWidth / (items.length - 1)) * i : innerWidth / 2);
                          const seriesColors = ['#2563eb', '#f97316', '#10b981', '#ef4444', '#7c3aed', '#0ea5e9'];
                          const axisArea = { width: padding.right - 40 };
                          const axisSpacing = 44;
                          return (
                            <g>
                              {[0.25, 0.5, 0.75].map((p) => (
                                <line key={`grid-${p}`} x1={padding.left} x2={padding.left + innerWidth} y1={padding.top + innerHeight * p} y2={padding.top + innerHeight * p} className={styles.gridLine} />
                              ))}
                              <line x1={padding.left} x2={padding.left + innerWidth} y1={padding.top + innerHeight} y2={padding.top + innerHeight} className={styles.axis} />
                              {currentGroup.keys.map((k, si) => {
                                const min = groupStats.minByKey[k as MetricKey] || 0;
                                const max = groupStats.maxByKey[k as MetricKey] || 0;
                                const color = seriesColors[si % seriesColors.length];
                                const scaleY = (v: number) => {
                                  if (max === min) return padding.top + innerHeight / 2;
                                  const t = (v - min) / (max - min);
                                  return padding.top + innerHeight - t * innerHeight;
                                };
                                const points = items.map((m, i) => {
                                  const v = typeof m[k] === 'number' ? (m[k] as number) : 0;
                                  return `${scaleX(i)},${scaleY(v)}`;
                                }).join(' ');
                                return (
                                  <g key={`series-${String(k)}`}>
                                    <polyline points={points} fill="none" style={{ stroke: color, strokeWidth: 2 }} />
                                    {items.map((m, i) => {
                                      const v = typeof m[k] === 'number' ? (m[k] as number) : 0;
                                      const cx = scaleX(i);
                                      const cy = scaleY(v);
                                      return (
                                        <g key={`pt-${m.id}-${String(k)}`}>
                                          <circle cx={cx} cy={cy} r={3.5} style={{ fill: color }} />
                                          <text x={cx} y={cy - 8} className={styles.valueText} textAnchor="middle">{formatValue(Math.round(v * 100) / 100)}</text>
                                        </g>
                                      );
                                    })}
                                    {(() => {
                                      const axisX = padding.left + innerWidth + 16 + si * axisSpacing;
                                      const ticks = [min, min + (max - min) * 0.25, min + (max - min) * 0.5, min + (max - min) * 0.75, max].map((v) => Math.round(v * 100) / 100);
                                      return (
                                        <g>
                                          <line x1={axisX} x2={axisX} y1={padding.top} y2={padding.top + innerHeight} style={{ stroke: color, strokeWidth: 1.5 }} />
                                          {ticks.map((t) => (
                                            <g key={`tick-${String(k)}-${t}`}>
                                              <line x1={axisX - 4} x2={axisX + 4} y1={scaleY(t)} y2={scaleY(t)} style={{ stroke: color, strokeWidth: 1.5 }} />
                                              <text x={axisX + 8} y={scaleY(t) + 4} className={styles.tickLabel} style={{ fill: color }}>{formatValue(t)}</text>
                                            </g>
                                          ))}
                                          <text x={axisX} y={padding.top - 8} className={styles.legendLabel} style={{ fill: color }} textAnchor="middle">{metricLabels[k as MetricKey]}</text>
                                        </g>
                                      );
                                    })()}
                                  </g>
                                );
                              })}
                              {items.map((m, i) => (
                                <text key={`x-${m.id}`} x={scaleX(i)} y={padding.top + innerHeight + 20} className={styles.tickLabel} textAnchor="middle">{m.name}</text>
                              ))}
                            </g>
                          );
                        })()
                      )}
                    </svg>
                  </div>
                </div>
              );
            })()
          )}
        </div>
      </div>
    </Modal>
  );
}
