import { useEffect, useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import { useAppSelector } from '@store/hooks';
import * as optimizerService from '@services/optimizerApi';
import type { OptimizerParameterGroup } from '@services/optimizerApi';
import styles from './OptimizerPlanComparePage.module.css';

type SortMetric = 'sharpeRatio' | 'totalReturn' | 'maxDrawdown';
type SortDirection = 'asc' | 'desc';

type SortState = Record<string, { metric: SortMetric; direction: SortDirection }>;

const defaultDirection: Record<SortMetric, SortDirection> = {
  sharpeRatio: 'desc',
  totalReturn: 'desc',
  maxDrawdown: 'asc'
};

const metricLabels: Record<SortMetric, string> = {
  sharpeRatio: '夏普比率',
  totalReturn: '总收益率',
  maxDrawdown: '最大回撤'
};

const formatNumber = (value: number, digits = 4): string => {
  if (!Number.isFinite(value)) {
    return '—';
  }
  return value.toFixed(digits);
};

const formatPercent = (value: number, digits = 2): string => {
  if (!Number.isFinite(value)) {
    return '—';
  }
  const scaled = Math.abs(value) <= 1 ? value * 100 : value;
  return `${scaled.toFixed(digits)}%`;
};

const OptimizerPlanComparePage = () => {
  const token = useAppSelector((state) => state.auth.token);
  const [groups, setGroups] = useState<OptimizerParameterGroup[]>([]);
  const [status, setStatus] = useState<'idle' | 'loading' | 'succeeded' | 'failed'>('idle');
  const [error, setError] = useState<string | null>(null);
  const [sortState, setSortState] = useState<SortState>({});

  useEffect(() => {
    if (!token) {
      setStatus('failed');
      setError('缺少访问令牌，无法加载组合对比数据');
      return;
    }
    let active = true;
    setStatus('loading');
    setError(null);
    optimizerService.listOptimizerParameterGroups(token)
      .then((items) => {
        if (!active) {
          return;
        }
        setGroups(items);
        setStatus('succeeded');
      })
      .catch((fetchError: unknown) => {
        if (!active) {
          return;
        }
        setStatus('failed');
        setError(fetchError instanceof Error ? fetchError.message : '加载组合对比数据失败，请稍后重试。');
      });
    return () => {
      active = false;
    };
  }, [token]);

  const groupedByHorizon = useMemo(() => {
    return groups.reduce<Record<string, OptimizerParameterGroup[]>>((acc, group) => {
      const list = acc[group.horizon] ?? [];
      list.push(group);
      acc[group.horizon] = list;
      return acc;
    }, {});
  }, [groups]);

  const resolveSortState = (horizon: string) => {
    return sortState[horizon] ?? { metric: 'sharpeRatio', direction: defaultDirection.sharpeRatio };
  };

  const handleSort = (horizon: string, metric: SortMetric) => {
    setSortState((previous) => {
      const current = previous[horizon];
      if (current && current.metric === metric) {
        const toggled: SortDirection = current.direction === 'asc' ? 'desc' : 'asc';
        return { ...previous, [horizon]: { metric, direction: toggled } };
      }
      return { ...previous, [horizon]: { metric, direction: defaultDirection[metric] } };
    });
  };

  const sortedHorizons = useMemo(() => {
    return Object.entries(groupedByHorizon)
      .map(([horizon, items]) => {
        const { metric, direction } = resolveSortState(horizon);
        const sorted = [...items].sort((left, right) => {
          const leftValue = left.metrics[metric];
          const rightValue = right.metrics[metric];
          if (!Number.isFinite(leftValue) && !Number.isFinite(rightValue)) {
            return 0;
          }
          if (!Number.isFinite(leftValue)) {
            return direction === 'asc' ? 1 : -1;
          }
          if (!Number.isFinite(rightValue)) {
            return direction === 'asc' ? -1 : 1;
          }
          const delta = leftValue - rightValue;
          return direction === 'asc' ? delta : -delta;
        });
        return { horizon, items: sorted, sort: resolveSortState(horizon) };
      })
      .sort((a, b) => a.horizon.localeCompare(b.horizon, 'zh-CN'));
  }, [groupedByHorizon, sortState]);

  return (
    <div className={styles.wrapper}>
      <header className={styles.header}>
        <div>
          <h1 className={styles.title}>优化计划横向对比</h1>
          <p className={styles.subtitle}>按照回测周期分组展示每个计划的收益、回撤与夏普表现。</p>
        </div>
        <div className={styles.statusBlock}>
          {status === 'loading' ? <span className={styles.status}>加载中...</span> : null}
          {status === 'failed' && error ? <span className={styles.error}>{error}</span> : null}
        </div>
      </header>

      {sortedHorizons.length === 0 && status === 'succeeded' ? (
        <p className={styles.empty}>暂无可对比的优化结果，请先执行至少一个优化任务。</p>
      ) : null}

      {sortedHorizons.map(({ horizon, items, sort }) => (
        <section key={horizon} className={styles.horizonSection}>
          <div className={styles.horizonHeader}>
            <h2 className={styles.horizonTitle}>{horizon}</h2>
            <span className={styles.sortLabel}>
              当前排序：{metricLabels[sort.metric]} · {sort.direction === 'asc' ? '升序' : '降序'}
            </span>
          </div>
          <div className={styles.tableWrapper}>
            <table className={styles.table}>
              <thead>
                <tr>
                  <th>计划</th>
                  <th>标的</th>
                  <th>
                    <button type="button" onClick={() => handleSort(horizon, 'sharpeRatio')} className={styles.sortButton}>
                      夏普比率
                      <span className={styles.sortIndicator} data-active={sort.metric === 'sharpeRatio'}>
                        {sort.metric === 'sharpeRatio' ? (sort.direction === 'asc' ? '↑' : '↓') : '↕'}
                      </span>
                    </button>
                  </th>
                  <th>
                    <button type="button" onClick={() => handleSort(horizon, 'totalReturn')} className={styles.sortButton}>
                      总收益率
                      <span className={styles.sortIndicator} data-active={sort.metric === 'totalReturn'}>
                        {sort.metric === 'totalReturn' ? (sort.direction === 'asc' ? '↑' : '↓') : '↕'}
                      </span>
                    </button>
                  </th>
                  <th>
                    <button type="button" onClick={() => handleSort(horizon, 'maxDrawdown')} className={styles.sortButton}>
                      最大回撤
                      <span className={styles.sortIndicator} data-active={sort.metric === 'maxDrawdown'}>
                        {sort.metric === 'maxDrawdown' ? (sort.direction === 'asc' ? '↑' : '↓') : '↕'}
                      </span>
                    </button>
                  </th>
                  <th>综合评分</th>
                  <th>排名</th>
                </tr>
              </thead>
              <tbody>
                {items.map((item) => (
                  <tr key={`${horizon}-${item.planId}`}> 
                    <td>
                      <Link to={`/optimizer/plans/${encodeURIComponent(item.planId)}`} className={styles.planLink}>
                        {item.planName}
                      </Link>
                    </td>
                    <td>{item.symbol}</td>
                    <td>{formatNumber(item.metrics.sharpeRatio)}</td>
                    <td>{formatPercent(item.metrics.totalReturn)}</td>
                    <td>{formatPercent(item.metrics.maxDrawdown)}</td>
                    <td>{formatNumber(item.metrics.score, 3)}</td>
                    <td className={styles.rankCell}>
                      <span>Sharpe {item.rankings.sharpeRatio ?? '—'}</span>
                      <span>收益 {item.rankings.totalReturn ?? '—'}</span>
                      <span>回撤 {item.rankings.maxDrawdown ?? '—'}</span>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      ))}
    </div>
  );
};

export default OptimizerPlanComparePage;
