import { useCallback, useMemo, useState } from 'react';
import Modal from '../../../components/modals/Modal';
import styles from './StrategyPerformanceModal.module.css';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import { loadStrategyPerformanceOrders } from '@store/thunks/strategies';
import { fetchStrategiesPerformanceEvaluate } from '@services/strategyApi';
import type { StrategyItem, StrategyOrderItem } from '@features/dashboard/types';

interface StrategyPerformanceModalProps {
  open: boolean;
  onClose: () => void;
  anchorStrategy?: StrategyItem | null;
}

type ViewMode = 'table' | 'chart';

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

const toIsoDate = (d: Date) => new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 10);

const startOfWeek = (d: Date) => {
  const day = d.getDay();
  const diff = (day === 0 ? 6 : day - 1); // Monday start
  const x = new Date(d);
  x.setDate(d.getDate() - diff);
  x.setHours(0, 0, 0, 0);
  return x;
};

const startOfMonth = (d: Date) => new Date(d.getFullYear(), d.getMonth(), 1);
const startOfYear = (d: Date) => new Date(d.getFullYear(), 0, 1);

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
  const [startDate, setStartDate] = useState<string>(() => toIsoDate(new Date()));
  const [endDate, setEndDate] = useState<string>(() => toIsoDate(new Date()));
  const [view, setView] = useState<ViewMode>('table');
  const [metrics, setMetrics] = useState<Record<string, AggregatedMetrics>>({});
  const [loading, setLoading] = useState<boolean>(false);
  const [sortKey, setSortKey] = useState<keyof AggregatedMetrics>('pnl');
  const [sortDir, setSortDir] = useState<'asc' | 'desc'>('desc');
  const [chartKey, setChartKey] = useState<keyof AggregatedMetrics>('pnl');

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
    const now = new Date();
    let s = new Date(now);
    let e = new Date(now);
    switch (preset) {
      case 'this-day':
        s.setHours(0, 0, 0, 0);
        e.setHours(23, 59, 59, 999);
        break;
      case 'this-week':
        s = startOfWeek(now);
        e.setHours(23, 59, 59, 999);
        break;
      case 'this-month':
        s = startOfMonth(now);
        e.setHours(23, 59, 59, 999);
        break;
      case 'this-year':
        s = startOfYear(now);
        e.setHours(23, 59, 59, 999);
        break;
      case 'one-week':
        s = new Date(now.getTime() - 7 * 24 * 3600 * 1000);
        break;
      case 'one-month':
        s = new Date(now);
        s.setMonth(s.getMonth() - 1);
        break;
      case 'to-this-day':
        s = new Date(2000, 0, 1);
        e.setHours(23, 59, 59, 999);
        break;
      default:
        break;
    }
    setStartDate(toIsoDate(s));
    setEndDate(toIsoDate(e));
  }, []);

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

  const CHART_GROUPS: Array<{ title: string; keys: Array<keyof AggregatedMetrics> }> = useMemo(() => ([
    { title: '收益能力', keys: ['pnl', 'sharpe', 'winRate'] },
    { title: '风险', keys: ['maxDrawdown', 'commission'] },
    { title: '活跃度', keys: ['trades', 'avgDurationSeconds'] },
  ]), []);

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
            <div>
              {CHART_GROUPS.map((group) => {
                const groupMax: Record<string, number> = {};
                group.keys.forEach((k) => {
                  groupMax[String(k)] = Math.max(...Object.values(metrics).map((m) => {
                    const v = m[k];
                    return typeof v === 'number' ? v : 0;
                  }), 0);
                });
                return (
                  <div key={group.title} className={styles.group}>
                    <div className={styles.groupTitle}>{group.title}</div>
                    {group.keys.map((k) => (
                      <div key={String(k)}>
                        <div className={styles.metricTitle}>{String(k)}</div>
                        <div>
                          {Object.values(metrics).map((m) => {
                            const value = typeof m[k] === 'number' ? (m[k] as number) : 0;
                            const max = groupMax[String(k)] || 0;
                            const width = max > 0 ? Math.max(1, Math.round((value / max) * 100)) : 1;
                            return (
                              <div key={`${m.id}-${String(k)}`} className={styles.barRow}>
                                <div style={{ width: 240 }}>{m.name} / {m.symbol}</div>
                                <div style={{ width: '100%' }}>
                                  <div className={styles.bar} style={{ width: `${width}%` }} />
                                </div>
                              </div>
                            );
                          })}
                        </div>
                      </div>
                    ))}
                  </div>
                );
              })}
            </div>
          )}
        </div>
      </div>
    </Modal>
  );
}
