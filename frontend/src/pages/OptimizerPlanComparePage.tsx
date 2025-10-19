import { useEffect, useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import { useAppSelector } from '@store/hooks';
import * as optimizerService from '@services/optimizerApi';
import type { OptimizerParameterGroup } from '@services/optimizerApi';
import styles from './OptimizerPlanComparePage.module.css';

type SortMetric = 'sharpeRatio' | 'totalReturn' | 'maxDrawdown' | 'score';
type SortDirection = 'asc' | 'desc';
type SortStatistic = 'mean' | 'median';

type SortState = Record<string, { metric: SortMetric; direction: SortDirection; statistic: SortStatistic }>;

const defaultDirection: Record<SortMetric, SortDirection> = {
  sharpeRatio: 'desc',
  totalReturn: 'desc',
  maxDrawdown: 'asc',
  score: 'desc'
};

const metricLabels: Record<SortMetric, string> = {
  sharpeRatio: '夏普比率',
  totalReturn: '总收益率',
  maxDrawdown: '最大回撤',
  score: '综合评分'
};

interface AggregatedMetricStats {
  mean: number | null;
  median: number | null;
}

interface AggregatedMetricSet {
  sharpeRatio: AggregatedMetricStats;
  totalReturn: AggregatedMetricStats;
  maxDrawdown: AggregatedMetricStats;
  score: AggregatedMetricStats;
}

interface AggregatedGroup {
  planId: string;
  planName: string;
  symbol: string;
  sampleCount: number;
  taskCount: number;
  metrics: AggregatedMetricSet;
}

interface HorizonAggregate {
  horizon: string;
  items: AggregatedGroup[];
  sort: { metric: SortMetric; direction: SortDirection; statistic: SortStatistic };
}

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

const resolveMean = (values: number[]): number | null => {
  if (values.length === 0) {
    return null;
  }
  const total = values.reduce((sum, current) => sum + current, 0);
  return total / values.length;
};

const resolveMedian = (values: number[]): number | null => {
  if (values.length === 0) {
    return null;
  }
  const sorted = [...values].sort((a, b) => a - b);
  const half = Math.floor(sorted.length / 2);
  if (sorted.length % 2 === 0) {
    return (sorted[half - 1] + sorted[half]) / 2;
  }
  return sorted[half];
};

const computeStats = (values: number[]): AggregatedMetricStats => {
  const filtered = values.filter((value) => Number.isFinite(value));
  return {
    mean: resolveMean(filtered),
    median: resolveMedian(filtered)
  };
};

const buildAggregatedGroup = (items: OptimizerParameterGroup[]): AggregatedGroup => {
  const first = items[0];
  const metrics = items.map((item) => item.metrics);
  const sharpeValues = metrics.map((metric) => metric.sharpeRatio);
  const returnValues = metrics.map((metric) => metric.totalReturn);
  const drawdownValues = metrics.map((metric) => metric.maxDrawdown);
  const scoreValues = metrics.map((metric) => metric.score);

  const stats: AggregatedMetricSet = {
    sharpeRatio: computeStats(sharpeValues),
    totalReturn: computeStats(returnValues),
    maxDrawdown: computeStats(drawdownValues),
    score: computeStats(scoreValues)
  };

  const sampleCount = metrics.filter((metric) =>
    Number.isFinite(metric.sharpeRatio) || Number.isFinite(metric.totalReturn) || Number.isFinite(metric.maxDrawdown)
  ).length;
  const taskCount = items.length;

  return {
    planId: first.planId,
    planName: first.planName,
    symbol: first.symbol,
    sampleCount,
    taskCount,
    metrics: stats
  };
};

const OptimizerPlanComparePage = () => {
  const token = useAppSelector((state) => state.auth.token);
  const [groups, setGroups] = useState<OptimizerParameterGroup[]>([]);
  const [status, setStatus] = useState<'idle' | 'loading' | 'succeeded' | 'failed'>('idle');
  const [error, setError] = useState<string | null>(null);
  const [sortState, setSortState] = useState<SortState>({});
  const [reloadIndex, setReloadIndex] = useState(0);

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
  }, [token, reloadIndex]);

  const groupedByHorizon = useMemo(() => {
    return groups.reduce<Record<string, OptimizerParameterGroup[]>>((acc, group) => {
      const list = acc[group.horizon] ?? [];
      list.push(group);
      acc[group.horizon] = list;
      return acc;
    }, {});
  }, [groups]);

  const resolveSortState = (horizon: string) => {
    return (
      sortState[horizon] ?? {
        metric: 'sharpeRatio',
        direction: defaultDirection.sharpeRatio,
        statistic: 'mean'
      }
    );
  };

  const handleMetricChange = (horizon: string, metric: SortMetric) => {
    setSortState((previous) => {
      const current = previous[horizon];
      if (current && current.metric === metric) {
        return previous;
      }
      return {
        ...previous,
        [horizon]: {
          metric,
          statistic: current?.statistic ?? 'mean',
          direction: defaultDirection[metric]
        }
      };
    });
  };

  const handleStatisticChange = (horizon: string, statistic: SortStatistic) => {
    setSortState((previous) => {
      const current = previous[horizon];
      if (current && current.statistic === statistic) {
        return previous;
      }
      const resolved = resolveSortState(horizon);
      return {
        ...previous,
        [horizon]: { ...resolved, statistic }
      };
    });
  };

  const handleDirectionToggle = (horizon: string) => {
    setSortState((previous) => {
      const resolved = resolveSortState(horizon);
      const toggled: SortDirection = resolved.direction === 'asc' ? 'desc' : 'asc';
      return {
        ...previous,
        [horizon]: { ...resolved, direction: toggled }
      };
    });
  };

  const aggregatedHorizons: HorizonAggregate[] = useMemo(() => {
    return Object.entries(groupedByHorizon)
      .map(([horizon, items]) => {
        const grouped = items.reduce<Record<string, OptimizerParameterGroup[]>>((acc, item) => {
          const key = item.planId;
          acc[key] = acc[key] ? [...acc[key], item] : [item];
          return acc;
        }, {});
        const aggregated = Object.values(grouped).map((list) => buildAggregatedGroup(list));
        const sortStateForHorizon = resolveSortState(horizon);
        const sorted = aggregated.sort((left, right) => {
          const leftValue = left.metrics[sortStateForHorizon.metric][sortStateForHorizon.statistic];
          const rightValue = right.metrics[sortStateForHorizon.metric][sortStateForHorizon.statistic];

          if (leftValue === null && rightValue === null) {
            return 0;
          }
          if (leftValue === null) {
            return sortStateForHorizon.direction === 'asc' ? 1 : -1;
          }
          if (rightValue === null) {
            return sortStateForHorizon.direction === 'asc' ? -1 : 1;
          }
          const delta = leftValue - rightValue;
          return sortStateForHorizon.direction === 'asc' ? delta : -delta;
        });
        return { horizon, items: sorted, sort: sortStateForHorizon };
      })
      .sort((a, b) => a.horizon.localeCompare(b.horizon, 'zh-CN'));
  }, [groupedByHorizon, sortState]);

  const handleRefresh = () => {
    if (status === 'loading') {
      return;
    }
    setReloadIndex((previous) => previous + 1);
  };

  return (
    <div className={styles.wrapper}>
      <header className={styles.header}>
        <div className={styles.titleBlock}>
          <h1 className={styles.title}>参数组横评</h1>
          <p className={styles.subtitle}>
            聚合同一计划下的参数组表现，可比较不同计划在夏普、收益与回撤维度的均值与中位数。
          </p>
        </div>
        <div className={styles.headerActions}>
          <button
            type="button"
            className={styles.refreshButton}
            onClick={handleRefresh}
            disabled={status === 'loading'}
          >
            {status === 'loading' ? '刷新中...' : '刷新数据'}
          </button>
          {status === 'failed' && error ? <span className={styles.error}>{error}</span> : null}
        </div>
      </header>

      <section className={styles.infoBar}>
        <p className={styles.infoText}>
          排序支持切换指标、均值/中位数及升降序，刷新后将基于最新优化任务重新聚合统计。
        </p>
      </section>

      {aggregatedHorizons.length === 0 && status === 'succeeded' ? (
        <div className={styles.empty}>
          <h2>暂无参数组数据</h2>
          <p>请先运行优化任务或等待其完成后，再回到此处查看聚合表现。</p>
        </div>
      ) : null}

      {aggregatedHorizons.map(({ horizon, items, sort }) => (
        <section key={horizon} className={styles.horizonSection}>
          <div className={styles.horizonHeader}>
            <div className={styles.horizonTitleBlock}>
              <h2 className={styles.horizonTitle}>{horizon}</h2>
              <span className={styles.horizonHint}>回测周期</span>
            </div>
            <div className={styles.sortControls}>
              <div className={styles.sortButtons}>
                {(['sharpeRatio', 'totalReturn', 'maxDrawdown', 'score'] as SortMetric[]).map((metric) => (
                  <button
                    key={metric}
                    type="button"
                    className={styles.sortButton}
                    data-active={sort.metric === metric}
                    onClick={() => handleMetricChange(horizon, metric)}
                  >
                    {metricLabels[metric]}
                  </button>
                ))}
              </div>
              <div className={styles.sortStatsToggle}>
                <button
                  type="button"
                  className={styles.statButton}
                  data-active={sort.statistic === 'mean'}
                  onClick={() => handleStatisticChange(horizon, 'mean')}
                >
                  均值
                </button>
                <button
                  type="button"
                  className={styles.statButton}
                  data-active={sort.statistic === 'median'}
                  onClick={() => handleStatisticChange(horizon, 'median')}
                >
                  中位数
                </button>
                <button
                  type="button"
                  className={styles.directionButton}
                  onClick={() => handleDirectionToggle(horizon)}
                  aria-label="切换排序方向"
                >
                  {sort.direction === 'asc' ? '升序 ↑' : '降序 ↓'}
                </button>
              </div>
            </div>
          </div>
          <div className={styles.cardGrid}>
            {items.map((item) => (
              <article key={`${horizon}-${item.planId}`} className={styles.planCard} data-testid="plan-aggregate-card">
                <header className={styles.planCardHeader}>
                  <div>
                    <Link to={`/optimizer/plans/${encodeURIComponent(item.planId)}`} className={styles.planLink}>
                      {item.planName}
                    </Link>
                    <div className={styles.symbol}>{item.symbol}</div>
                  </div>
                  <div className={styles.badgeGroup}>
                    <span className={styles.badge}>
                      样本量
                      <strong>{item.sampleCount}</strong>
                    </span>
                    <span className={styles.badge}>
                      任务数
                      <strong>{item.taskCount}</strong>
                    </span>
                  </div>
                </header>
                <div className={styles.metricGrid}>
                  <div className={styles.metricBlock}>
                    <span className={styles.metricLabel}>夏普比率</span>
                    <div className={styles.metricValues}>
                      <span>均值 {formatNumber(item.metrics.sharpeRatio.mean ?? Number.NaN)}</span>
                      <span>中位 {formatNumber(item.metrics.sharpeRatio.median ?? Number.NaN)}</span>
                    </div>
                  </div>
                  <div className={styles.metricBlock}>
                    <span className={styles.metricLabel}>总收益率</span>
                    <div className={styles.metricValues}>
                      <span>均值 {formatPercent(item.metrics.totalReturn.mean ?? Number.NaN)}</span>
                      <span>中位 {formatPercent(item.metrics.totalReturn.median ?? Number.NaN)}</span>
                    </div>
                  </div>
                  <div className={styles.metricBlock}>
                    <span className={styles.metricLabel}>最大回撤</span>
                    <div className={styles.metricValues}>
                      <span>均值 {formatPercent(item.metrics.maxDrawdown.mean ?? Number.NaN)}</span>
                      <span>中位 {formatPercent(item.metrics.maxDrawdown.median ?? Number.NaN)}</span>
                    </div>
                  </div>
                  <div className={styles.metricBlock}>
                    <span className={styles.metricLabel}>综合评分</span>
                    <div className={styles.metricValues}>
                      <span>均值 {formatNumber(item.metrics.score.mean ?? Number.NaN, 3)}</span>
                      <span>中位 {formatNumber(item.metrics.score.median ?? Number.NaN, 3)}</span>
                    </div>
                  </div>
                </div>
              </article>
            ))}
          </div>
        </section>
      ))}
    </div>
  );
};

export default OptimizerPlanComparePage;
