import { useEffect, useMemo, useState } from 'react';
import clsx from 'clsx';
import type {
  StrategyFallbackMode,
  StrategyItem,
  StrategyMetricsSnapshot,
  StrategyPerformanceSnapshot,
  StrategyDetailSummary,
  StrategyRiskSettings,
  StrategyRuntimeDetail,
  StrategyPerformancePoint,
  StrategyDistributionPoint,
  StrategyPnLCalendar,
  StrategyCandlesSnapshot
} from '@features/dashboard/types';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import {
  loadStrategyPerformance,
  loadStrategyDetail,
  loadStrategyRuntime,
  updateStrategySummarySettings,
  loadStrategyRiskSettings,
  saveStrategyRiskSettings,
  loadStrategyCandles
} from '@store/thunks/strategies';
import styles from './StrategyDetailPanel.module.css';
import { buildSparklinePath, buildMonthCells } from './visualUtils';
import {
  buildDomRuntimeMetrics,
  DomRuntimeMetricsViewModel,
  formatReceivingStatus,
  formatRuntimeSeconds,
  formatStopPrice,
  RuntimeLogTone
} from './runtimeMetrics';

type DetailTab = 'summary' | 'risk' | 'orders' | 'visual' | 'candles' | 'calendar';

type MetricValue = number | string | null | undefined;

interface StrategyDetailPanelProps {
  strategy: StrategyItem | null;
  metrics: StrategyMetricsSnapshot | null;
  performance: StrategyPerformanceSnapshot | null;
  fallbackMode: StrategyFallbackMode;
  initialTab?: DetailTab;
}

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

const DATA_SOURCE_LABELS: Record<string, string> = {
  'market-data': 'Market Data Feed',
  'historical-cache': 'Historical Cache',
  'simulated-feed': 'Simulated Feed',
  'external-provider': 'External Provider'
};

const getDataSourceLabel = (value: string | null | undefined): string | null => {
  if (!value) {
    return null;
  }
  const normalized = value.trim();
  if (!normalized) {
    return null;
  }
  return DATA_SOURCE_LABELS[normalized] ?? normalized;
};

const CANDLE_INTERVAL_OPTIONS: Array<{ label: string; value: string }> = [
  { label: '1 Min', value: '1m' },
  { label: '5 Min', value: '5m' },
  { label: '15 Min', value: '15m' },
  { label: '1 Hour', value: '1h' }
];

const RUNTIME_LOG_LEVEL_CLASS: Record<RuntimeLogTone, string> = {
  info: styles.runtimeLogLevelInfo,
  warning: styles.runtimeLogLevelWarning,
  error: styles.runtimeLogLevelError,
  success: styles.runtimeLogLevelSuccess,
  debug: styles.runtimeLogLevelDebug
};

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

const buildDataFeedHint = (metrics: DomRuntimeMetricsViewModel): string | null => {
  const parts: string[] = [];

  if (metrics.dataPushActive) {
    parts.push('推送中');
  } else if (metrics.dataPushEnabled) {
    parts.push('待激活');
  } else {
    parts.push('未启用');
  }

  if (metrics.dataPushSubscription) {
    parts.push(`订阅 ${metrics.dataPushSubscription}`);
  }

  if (metrics.dataPushSymbol) {
    parts.push(`标的 ${metrics.dataPushSymbol}`);
  }

  if (metrics.dataPushLastTimestamp) {
    parts.push(`上次DOM ${metrics.dataPushLastTimestamp}`);
  }

  if (metrics.dataFeedLogs.length) {
    parts.push(`Latest ${metrics.dataFeedLogs.length} entries`);
  }

  if (!parts.length) {
    return null;
  }

  return parts.join(' · ');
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

const parseDataSourceValue = (value: string | null | undefined): string => {
  if (!value) {
    return '';
  }
  const [rawSource] = value.split(':', 2);
  return rawSource?.trim() ?? '';
};

const SparklineChart = ({
  data,
  color = '#2f80ed',
  height = 120
}: {
  data: StrategyPerformancePoint[];
  color?: string;
  height?: number;
}) => {
  if (!data.length) {
    return <div className={styles.chartPlaceholder}>暂无数据</div>;
  }
  const path = buildSparklinePath(data);
  return (
    <svg className={styles.chartCanvas} viewBox="0 0 100 100" preserveAspectRatio="none" style={{ height }}>
      <path d={path} fill="none" stroke={color} strokeWidth={1.5} />
    </svg>
  );
};

const DistributionChart = ({
  data,
  positiveColor = '#27ae60',
  negativeColor = '#eb5757'
}: {
  data: StrategyDistributionPoint[];
  positiveColor?: string;
  negativeColor?: string;
}) => {
  if (!data.length) {
    return <div className={styles.chartPlaceholder}>暂无数据</div>;
  }
  const maxValue = Math.max(...data.map((entry) => entry.value || 0), 1);
  return (
    <div className={styles.barChart}>
      {data.map((entry) => {
        const heightPercent = Math.max(4, (entry.value / maxValue) * 100);
        const color = entry.bucket.startsWith('-') ? negativeColor : positiveColor;
        return (
          <div key={entry.bucket} className={styles.barChartColumn}>
            <div
              className={styles.barChartBar}
              style={{ height: `${heightPercent}%`, backgroundColor: color }}
            />
            <div className={styles.barChartLabel}>{entry.bucket}</div>
          </div>
        );
      })}
    </div>
  );
};

const WinLossSummary = ({ data }: { data: StrategyDistributionPoint[] }) => {
  const wins = data.find((entry) => entry.bucket.toLowerCase().includes('win') || entry.bucket === 'win');
  const losses = data.find((entry) => entry.bucket.toLowerCase().includes('loss') || entry.bucket === 'loss');
  const total = (wins?.value ?? 0) + (losses?.value ?? 0);
  const winRate = total > 0 ? ((wins?.value ?? 0) / total) * 100 : 0;
  return (
    <div className={styles.winLossSummary}>
      <div>
        <span className={styles.winIndicator}>胜</span>
        <strong>{wins?.value ?? 0}</strong>
      </div>
      <div>
        <span className={styles.lossIndicator}>负</span>
        <strong>{losses?.value ?? 0}</strong>
      </div>
      <div className={styles.winRate}>胜率 {winRate.toFixed(1)}%</div>
    </div>
  );
};

const CandlestickChart = ({ snapshot }: { snapshot: StrategyCandlesSnapshot | null }) => {
  if (!snapshot?.candles.length) {
    return <div className={styles.chartPlaceholderLarge}>暂无蜡烛数据。</div>;
  }
  const candles = snapshot.candles;
  const highs = candles.map((candle) => candle.high);
  const lows = candles.map((candle) => candle.low);
  const maxHigh = Math.max(...highs);
  const minLow = Math.min(...lows);
  const range = maxHigh - minLow || 1;
  const width = 100;
  const height = 100;
  const barWidth = Math.max(0.4, 60 / candles.length);

  return (
    <svg className={styles.candlestickChart} viewBox={`0 0 ${width} ${height}`} preserveAspectRatio="none">
      {candles.map((candle, index) => {
        const x = (index / candles.length) * width + barWidth / 2;
        const highY = height - ((candle.high - minLow) / range) * height;
        const lowY = height - ((candle.low - minLow) / range) * height;
        const openY = height - ((candle.open - minLow) / range) * height;
        const closeY = height - ((candle.close - minLow) / range) * height;
        const bullish = candle.close >= candle.open;
        const color = bullish ? '#2f80ed' : '#eb5757';
        const bodyTop = Math.min(openY, closeY);
        const bodyHeight = Math.max(Math.abs(closeY - openY), 0.5);
        return (
          <g key={`${candle.timestamp}-${index}`}>
            <line x1={x} x2={x} y1={highY} y2={lowY} stroke={color} strokeWidth={0.8} />
            <rect
              x={x - barWidth / 2}
              y={bodyTop}
              width={barWidth}
              height={bodyHeight}
              fill={color}
              opacity={0.8}
            />
          </g>
        );
      })}
    </svg>
  );
};

const CalendarView = ({ calendar }: { calendar: StrategyPnLCalendar | null }) => {
  if (!calendar || !calendar.months.length) {
    return <div className={styles.calendarPlaceholder}>暂无日历数据。</div>;
  }
  return (
    <div className={styles.calendarGrid}>
      {calendar.months.map((month) => {
        const cells = buildMonthCells(month);
        return (
          <div key={month.month} className={styles.calendarMonth}>
            <div className={styles.calendarMonthHeader}>{month.month}</div>
            <div className={styles.calendarWeekdays}>
              {['日', '一', '二', '三', '四', '五', '六'].map((day) => (
                <span key={day}>{day}</span>
              ))}
            </div>
            <div className={styles.calendarDays}>
              {cells.map((cell, index) => {
                if (cell.type === 'empty') {
                  return <span key={`empty-${month.month}-${index}`} className={styles.calendarDayEmpty} />;
                }
                const positive = (cell.pnl ?? 0) > 0;
                const negative = (cell.pnl ?? 0) < 0;
                return (
                  <span
                    key={`day-${month.month}-${cell.day}`}
                    className={clsx(
                      styles.calendarDay,
                      positive && styles.calendarDayPositive,
                      negative && styles.calendarDayNegative
                    )}
                  >
                    <strong>{cell.day}</strong>
                    <em>{cell.pnl === null ? '—' : cell.pnl.toFixed(0)}</em>
                  </span>
                );
              })}
            </div>
          </div>
        );
      })}
    </div>
  );
};

const parseNumericInput = (value: string): number | null => {
  const trimmed = value.trim();
  if (!trimmed) {
    return null;
  }
  const parsed = Number(trimmed);
  if (!Number.isFinite(parsed)) {
    return null;
  }
  return parsed;
};

const useDomRuntimeMetrics = (runtime: StrategyRuntimeDetail | null): DomRuntimeMetricsViewModel =>
  useMemo(() => buildDomRuntimeMetrics(runtime), [runtime]);

function StrategyDetailPanel({
  strategy,
  metrics,
  performance,
  fallbackMode,
  initialTab = 'summary'
}: StrategyDetailPanelProps) {
  const dispatch = useAppDispatch();
  const [activeTab, setActiveTab] = useState<DetailTab>(initialTab);
  const [selectedPeriod, setSelectedPeriod] = useState<string>('day');
  const [candlesInterval, setCandlesInterval] = useState<string>('5m');
  const [candlesIncludeDom, setCandlesIncludeDom] = useState<boolean>(false);
  const [candlesIncludeTrend, setCandlesIncludeTrend] = useState<boolean>(true);

  const detail: StrategyDetailSummary | null = useAppSelector((state) =>
    strategy?.id ? state.strategies.details[strategy.id] ?? null : null
  );
  const detailStatus = useAppSelector((state) =>
    strategy?.id ? state.strategies.detailStatus[strategy.id] ?? 'idle' : 'idle'
  );
  const detailError = useAppSelector((state) =>
    strategy?.id ? state.strategies.detailError[strategy.id] : undefined
  );
  const runtimeDetail: StrategyRuntimeDetail | null = useAppSelector((state) =>
    strategy?.id ? state.strategies.runtime[strategy.id] ?? null : null
  );
  const runtimeStatus = useAppSelector((state) =>
    strategy?.id ? state.strategies.runtimeStatus[strategy.id] ?? 'idle' : 'idle'
  );
  const runtimeError = useAppSelector((state) =>
    strategy?.id ? state.strategies.runtimeError[strategy.id] : undefined
  );
  const riskSettings: StrategyRiskSettings | null = useAppSelector((state) =>
    strategy?.id ? state.strategies.risk[strategy.id] ?? null : null
  );
  const riskStatus = useAppSelector((state) =>
    strategy?.id ? state.strategies.riskStatus[strategy.id] ?? 'idle' : 'idle'
  );
  const riskError = useAppSelector((state) =>
    strategy?.id ? state.strategies.riskError[strategy.id] : undefined
  );
  const summaryStatus = useAppSelector((state) =>
    strategy?.id ? state.strategies.summaryStatus[strategy.id] ?? 'idle' : 'idle'
  );
  const summaryError = useAppSelector((state) =>
    strategy?.id ? state.strategies.summaryError[strategy.id] : undefined
  );
  const riskSaveStatus = useAppSelector((state) =>
    strategy?.id ? state.strategies.riskSaveStatus[strategy.id] ?? 'idle' : 'idle'
  );
  const riskSaveError = useAppSelector((state) =>
    strategy?.id ? state.strategies.riskSaveError[strategy.id] : undefined
  );
  const candlesSnapshot: StrategyCandlesSnapshot | null = useAppSelector((state) =>
    strategy?.id ? state.strategies.candles[strategy.id] ?? null : null
  );
  const candlesStatus = useAppSelector((state) =>
    strategy?.id ? state.strategies.candlesStatus[strategy.id] ?? 'idle' : 'idle'
  );
  const candlesError = useAppSelector((state) =>
    strategy?.id ? state.strategies.candlesError[strategy.id] : undefined
  );

  const [summarySymbol, setSummarySymbol] = useState<string>('');

  const [riskMaxPosition, setRiskMaxPosition] = useState<string>('');
  const [riskLossThreshold, setRiskLossThreshold] = useState<string>('');
  const [riskLossDuration, setRiskLossDuration] = useState<string>('');
  const [riskForbidPyramiding, setRiskForbidPyramiding] = useState<boolean>(false);
  const [riskNotifyOnBreach, setRiskNotifyOnBreach] = useState<boolean>(true);

  const baselineSummary = useMemo(() => {
    if (!strategy?.id) {
      return { symbol: '', source: '', origin: '' };
    }
    const symbol = detail?.primarySymbol ?? strategy.symbol ?? '';
    const dataSourceRaw = detail?.dataSource ?? strategy.dataSource ?? null;
    const source = parseDataSourceValue(dataSourceRaw);
    const origin = (detail?.strategyOrigin ?? strategy.strategyOrigin ?? '').toLowerCase();
    return {
      symbol,
      source,
      origin: origin || ''
    };
  }, [
    strategy?.id,
    detail?.primarySymbol,
    detail?.dataSource,
    detail?.strategyOrigin,
    strategy?.symbol,
    strategy?.dataSource,
    strategy?.strategyOrigin
  ]);

  useEffect(() => {
    if (!strategy?.id) {
      setSummarySymbol('');
      return;
    }
    setSummarySymbol(baselineSummary.symbol);
  }, [strategy?.id, baselineSummary.symbol]);

  const baselineRisk = useMemo(() => {
    const settings = riskSettings ?? null;
    const maxPosition = settings?.maxPosition;
    const lossThreshold = settings?.lossThreshold;
    const lossDuration = settings?.lossDurationMinutes;
    return {
      maxPosition: typeof maxPosition === 'number' && Number.isFinite(maxPosition) ? String(maxPosition) : '',
      lossThreshold: typeof lossThreshold === 'number' && Number.isFinite(lossThreshold) ? String(lossThreshold) : '',
      lossDuration: typeof lossDuration === 'number' && Number.isFinite(lossDuration) ? String(lossDuration) : '',
      forbidPyramiding: settings?.forbidPyramiding ?? false,
      notifyOnBreach: settings?.notifyOnBreach ?? true
    };
  }, [riskSettings]);

  useEffect(() => {
    if (!strategy?.id) {
      setRiskMaxPosition('');
      setRiskLossThreshold('');
      setRiskLossDuration('');
      setRiskForbidPyramiding(false);
      setRiskNotifyOnBreach(true);
      return;
    }
    setRiskMaxPosition(baselineRisk.maxPosition);
    setRiskLossThreshold(baselineRisk.lossThreshold);
    setRiskLossDuration(baselineRisk.lossDuration);
    setRiskForbidPyramiding(baselineRisk.forbidPyramiding);
    setRiskNotifyOnBreach(baselineRisk.notifyOnBreach);
  }, [
    strategy?.id,
    baselineRisk.maxPosition,
    baselineRisk.lossThreshold,
    baselineRisk.lossDuration,
    baselineRisk.forbidPyramiding,
    baselineRisk.notifyOnBreach
  ]);

  const summaryDirty = useMemo(() => {
    if (!strategy?.id) {
      return false;
    }
    const normalizedSymbol = summarySymbol.trim();
    const normalizedBaselineSymbol = baselineSummary.symbol.trim();
    return normalizedSymbol !== normalizedBaselineSymbol;
  }, [strategy?.id, summarySymbol, baselineSummary.symbol]);

  const detailParameters: Record<string, unknown> | null = detail?.parameters ?? null;
  const parameterTemplate =
    detailParameters && typeof detailParameters['strategy_type'] === 'string'
      ? (detailParameters['strategy_type'] as string)
      : null;

  const getParameterValue = (name: string): string | null => {
    if (detailParameters && Object.prototype.hasOwnProperty.call(detailParameters, name)) {
      const value = detailParameters[name];
      if (value === null || value === undefined) {
        return null;
      }
      return typeof value === 'string' ? value : String(value);
    }
    const parameterEntry = strategy?.parameters?.find((parameter) => parameter.name === name);
    if (parameterEntry) {
      const value = parameterEntry.value ?? parameterEntry.defaultValue ?? null;
      if (value === null || value === undefined) {
        return null;
      }
      return typeof value === 'string' ? value : String(value);
    }
    return null;
  };

  const parameterDataSource = getParameterValue('data_source');
  const parameterDomChannel = getParameterValue('dom_channel');
  const rawSubscriptionId = getParameterValue('subscription_id');
  const rawRedisChannelPrefix = getParameterValue('redis_channel_prefix');

  const resolvedTemplate = useMemo(() => {
    const fromDetail = detail?.strategyType;
    if (typeof fromDetail === 'string' && fromDetail.trim()) {
      return fromDetail.trim();
    }
    const fromStrategy = strategy?.templateId;
    if (typeof fromStrategy === 'string' && fromStrategy.trim()) {
      return fromStrategy.trim();
    }
    if (typeof parameterTemplate === 'string' && parameterTemplate.trim()) {
      return parameterTemplate.trim();
    }
    const fallbackName = strategy?.id ?? strategy?.name ?? null;
    return fallbackName ?? null;
  }, [detail?.strategyType, strategy?.templateId, strategy?.id, strategy?.name, parameterTemplate]);

  const resolvedDataSourceLabel = useMemo(() => {
    const candidate =
      (typeof detail?.dataSource === 'string' && detail.dataSource.trim())
        ? detail.dataSource.trim()
        : (typeof strategy?.dataSource === 'string' && strategy.dataSource.trim())
            ? strategy.dataSource.trim()
            : parameterDataSource && parameterDataSource.trim()
                ? parameterDataSource.trim()
                : null;
    if (candidate) {
      return getDataSourceLabel(candidate);
    }
    if (resolvedTemplate) {
      const normalized = resolvedTemplate.toLowerCase();
      if (normalized.includes('dom')) {
        return 'DOM Feed';
      }
      if (normalized.includes('candle') || normalized.includes('mean')) {
        return 'Market Data Feed';
      }
    }
    return 'Market Data Feed';
  }, [detail?.dataSource, strategy?.dataSource, parameterDataSource, resolvedTemplate]);

  const subscriptionId =
    rawSubscriptionId && rawSubscriptionId.trim()
      ? rawSubscriptionId.trim()
      : detail?.primarySymbol ?? strategy?.symbol ?? strategy?.id ?? null;

  const redisChannelPrefix = useMemo(() => {
    if (rawRedisChannelPrefix && rawRedisChannelPrefix.trim()) {
      return rawRedisChannelPrefix.trim();
    }
    if (parameterDomChannel && parameterDomChannel.includes('.')) {
      const [prefix] = parameterDomChannel.split('.', 1);
      if (prefix.trim()) {
        return `${prefix.trim()}.`;
      }
    }
    if (strategy?.id) {
      const slug = strategy.id
        .toLowerCase()
        .replace(/[^a-z0-9]+/g, '-')
        .replace(/^-+|-+$/g, '');
      if (slug) {
        return `strategy:${slug}:`;
      }
    }
    return null;
  }, [rawRedisChannelPrefix, parameterDomChannel, strategy?.id]);

  const selectedPeriodLabel = useMemo(() => {
    const option = PERIOD_OPTIONS.find((item) => item.value === selectedPeriod);
    return option?.label ?? selectedPeriod;
  }, [selectedPeriod]);

  const riskDirty = useMemo(() => {
    if (!strategy?.id) {
      return false;
    }
    return (
      riskMaxPosition.trim() !== baselineRisk.maxPosition.trim() ||
      riskLossThreshold.trim() !== baselineRisk.lossThreshold.trim() ||
      riskLossDuration.trim() !== baselineRisk.lossDuration.trim() ||
      riskForbidPyramiding !== baselineRisk.forbidPyramiding ||
      riskNotifyOnBreach !== baselineRisk.notifyOnBreach
    );
  }, [
    strategy?.id,
    riskMaxPosition,
    riskLossThreshold,
    riskLossDuration,
    riskForbidPyramiding,
    riskNotifyOnBreach,
    baselineRisk.maxPosition,
    baselineRisk.lossThreshold,
    baselineRisk.lossDuration,
    baselineRisk.forbidPyramiding,
    baselineRisk.notifyOnBreach
  ]);

  useEffect(() => {
    setSelectedPeriod('day');
    setActiveTab('summary');
    setCandlesInterval('5m');
    setCandlesIncludeDom(false);
    setCandlesIncludeTrend(true);
  }, [strategy?.id]);

  useEffect(() => {
    if (!strategy?.id) {
      return;
    }
    void dispatch(loadStrategyDetail({ strategyId: strategy.id }));
    void dispatch(loadStrategyRiskSettings({ strategyId: strategy.id }));
  }, [dispatch, strategy?.id]);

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

  useEffect(() => {
    if (!strategy?.id || activeTab !== 'candles') {
      return;
    }
    void dispatch(
      loadStrategyCandles({
        strategyId: strategy.id,
        interval: candlesInterval,
        dom: candlesIncludeDom,
        trend: candlesIncludeTrend
      })
    );
  }, [
    dispatch,
    strategy?.id,
    activeTab,
    candlesInterval,
    candlesIncludeDom,
    candlesIncludeTrend
  ]);

  const domRuntimeMetrics = useDomRuntimeMetrics(runtimeDetail);
  const runtimeLogHintText = buildDataFeedHint(domRuntimeMetrics);

  const performanceSummary = useMemo(
    () => performance?.summary ?? {},
    [performance?.summary]
  );
  const performanceCharts = performance?.charts ?? null;
  const calendarData = performance?.calendar ?? null;

  const totalTriggers = useMemo(() => {
    if (runtimeDetail?.triggerCount != null) {
      return runtimeDetail.triggerCount;
    }
    if (detail?.triggerCount != null) {
      return detail.triggerCount;
    }
    return strategy?.triggerCount ?? null;
  }, [runtimeDetail?.triggerCount, detail?.triggerCount, strategy?.triggerCount]);

  const runtimeSummaryMetrics: Record<string, number | string | null> =
    (runtimeDetail?.snapshot.summary as Record<string, number | string | null> | null) ?? {};
  const totalTrades = useMemo<MetricValue>(() => {
    const keys = ['trade_count', 'trades', 'total_trades', 'execution_count', 'executions'];
    const performanceValue = resolveMetricValue(performanceSummary, keys);
    if (performanceValue !== null && performanceValue !== undefined) {
      return performanceValue;
    }
    const runtimeValue = resolveMetricValue(runtimeSummaryMetrics, keys);
    if (runtimeValue !== null && runtimeValue !== undefined) {
      return runtimeValue;
    }
    return null;
  }, [performanceSummary, runtimeSummaryMetrics]);

  const lastTriggered = useMemo(() => {
    if (runtimeDetail?.lastTriggeredAt) {
      return runtimeDetail.lastTriggeredAt;
    }
    if (detail?.lastTriggeredAt) {
      return detail.lastTriggeredAt;
    }
    if (strategy?.lastTriggeredAt) {
      return strategy.lastTriggeredAt;
    }
    if (performance?.orders?.length) {
      return performance.orders[0]?.timestamp ?? strategy?.lastUpdatedAt ?? null;
    }
    return strategy?.lastUpdatedAt ?? null;
  }, [runtimeDetail?.lastTriggeredAt, detail?.lastTriggeredAt, strategy?.lastTriggeredAt, performance, strategy?.lastUpdatedAt]);

  const summarySaving = summaryStatus === 'loading';
  const summarySucceeded = summaryStatus === 'succeeded';
  const summaryFailed = summaryStatus === 'failed';
  const summaryDisabled = summarySaving || detailStatus === 'loading';
  const runtimeLoading = runtimeStatus === 'loading';
  const riskLoading = riskStatus === 'loading' && !riskSettings;
  const riskSaving = riskSaveStatus === 'loading';
  const riskSaveSucceeded = riskSaveStatus === 'succeeded';
  const riskSaveFailed = riskSaveStatus === 'failed';
  const runtimeRefreshedAt = runtimeDetail?.snapshot?.refreshedAt ?? null;
  const runtimeStatusText = runtimeDetail
    ? runtimeDetail.status.active
      ? '运行中'
      : runtimeDetail.status.enabled
        ? '待调度'
        : '未启用'
    : '未加载';

  const summaryMessage = summarySaving
    ? '保存中...'
    : summaryFailed
      ? summaryError ?? '保存摘要信息失败'
      : detailStatus === 'loading' && !detail
        ? '正在加载策略详情...'
        : summarySucceeded
          ? '摘要设置已更新'
          : detailError
            ? detailError
            : '更新主符号后请保存。';

  const riskMessage = riskSaving
    ? '保存中...'
    : riskSaveFailed
      ? riskSaveError ?? '保存风险设置失败'
      : riskSaveSucceeded
        ? '风险设置已更新'
        : riskError
          ? riskError
          : '配置策略级风险阈值以限制持仓和损失。';
  const candlesLoading = candlesStatus === 'loading';
  const candlesFailed = candlesStatus === 'failed';

  const handleRefreshRuntime = () => {
    if (!strategy?.id) {
      return;
    }
    void dispatch(
      loadStrategyRuntime({
        strategyId: strategy.id,
        refresh: true
      })
    );
  };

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

  const scheduleConfig = detail?.schedule ?? strategy?.schedule ?? null;
  const scheduleWindows = scheduleConfig?.windows ?? [];
  const scheduleTimezone = scheduleConfig?.timezone ?? '本地时区';

  const parameterList = useMemo(() => {
    if (strategy.parameters && strategy.parameters.length) {
      return strategy.parameters;
    }
    if (detailParameters) {
      return Object.entries(detailParameters).map(([name, value]) => ({
        name,
        label: name,
        type: null,
        value,
        defaultValue: null,
        description: null,
        options: null,
        min: null,
        max: null,
        step: null
      }));
    }
    return [];
  }, [strategy.parameters, detailParameters]);

  return (
    <div className={styles.panel}>
      <header className={styles.panelHeader}>
        <div className={styles.headerMeta}>
          <h2 className={styles.panelTitle}>
            {strategy.name} - {strategy.symbol}
          </h2>
          <div className={styles.metaGrid}>
            <div className={styles.metaItem}>
              <span className={styles.metaLabel}>Template</span>
              <span className={styles.metaValue}>{resolvedTemplate ?? '—'}</span>
            </div>
            <div className={styles.metaItem}>
              <span className={styles.metaLabel}>Trades</span>
              <span className={styles.metaValue}>{formatNumber(totalTrades, 0)}</span>
            </div>
            <div className={styles.metaItem}>
              <span className={styles.metaLabel}>Data Source</span>
              <span className={styles.metaValue}>{resolvedDataSourceLabel}</span>
            </div>
            <div className={styles.metaItem}>
              <span className={styles.metaLabel}>Total Triggers</span>
              <span className={styles.metaValue}>
                {totalTriggers !== null && totalTriggers !== undefined
                  ? formatNumber(totalTriggers, 0)
                  : formatNumber(resolveMetricValue(performanceSummary, ['trigger_count', 'total_triggers']), 0)}
              </span>
            </div>
            <div className={styles.metaItem}>
              <span className={styles.metaLabel}>Last Triggered</span>
              <span className={styles.metaValue}>{formatTimestamp(lastTriggered)}</span>
            </div>
          </div>
          <div className={styles.metaNote}>以上指标基于所选 Interval（{selectedPeriodLabel}）统计</div>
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
                    <div className={styles.detailValue}>{detail?.primarySymbol ?? strategy.symbol}</div>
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
                    <div className={styles.detailValue}>{detail?.description ?? strategy.description ?? '暂无描述'}</div>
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
                <div className={styles.formRow}>
                  <label htmlFor="summary-primary-symbol">Primary Symbol</label>
                  <input
                    id="summary-primary-symbol"
                    type="text"
                    value={summarySymbol}
                    onChange={(event) => setSummarySymbol(event.target.value)}
                    disabled={summaryDisabled || !strategy.id}
                  />
                </div>
                <div className={styles.detailGrid}>
                  <div>
                    <div className={styles.detailLabel}>Data Source</div>
                    <div className={styles.detailValue}>{resolvedDataSourceLabel ?? '—'}</div>
                  </div>
                  <div>
                    <div className={styles.detailLabel}>Subscription ID</div>
                    <div className={styles.detailValue}>{subscriptionId ?? '—'}</div>
                  </div>
                  <div>
                    <div className={styles.detailLabel}>Redis Channel Prefix</div>
                    <div className={styles.detailValue}>{redisChannelPrefix ?? '—'}</div>
                  </div>
                </div>
                <div className={styles.formActions}>
                  <button
                    type="button"
                    onClick={() => {
                      setSummarySymbol(baselineSummary.symbol);
                    }}
                    disabled={!summaryDirty || summaryDisabled}
                  >
                    Reset
                  </button>
                  <button
                    type="button"
                    onClick={() => {
                      if (!strategy?.id) {
                        return;
                      }
                      const payload = {
                        strategyId: strategy.id,
                        primarySymbol: summarySymbol.trim() || null
                      };
                      void dispatch(updateStrategySummarySettings(payload));
                    }}
                    disabled={!summaryDirty || summaryDisabled || !strategy.id}
                  >
                    Save Changes
                  </button>
                </div>
                <div
                  className={clsx(
                    styles.statusMessage,
                    summarySucceeded && styles.statusSuccess,
                    (summaryFailed || detailError) && styles.statusError
                  )}
                >
                  {summaryMessage}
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
                    状态：{runtimeStatusText} · 上次刷新：{formatTimestamp(runtimeRefreshedAt)}
                  </div>
                </div>
                <div className={styles.runtimeActions}>
                  <button
                    type="button"
                    className={styles.refreshButton}
                    onClick={handleRefreshRuntime}
                    disabled={runtimeLoading || !strategy.id}
                  >
                    {runtimeLoading ? '刷新中...' : 'Refresh'}
                  </button>
                </div>
              </div>
              {runtimeError ? (
                <div className={clsx(styles.statusMessage, styles.statusError)}>{runtimeError}</div>
              ) : null}
              {runtimeLoading ? <div className={styles.formHint}>刷新中，指标可能延迟。</div> : null}
              <div className={styles.runtimeMetricsGrid}>
                <div className={styles.runtimeMetric}>
                  <div className={styles.runtimeMetricLabel}>Receiving Data</div>
                  <div
                    className={clsx(
                      styles.runtimeMetricValue,
                      domRuntimeMetrics.isReceivingData === true && styles.runtimeMetricPositive,
                      domRuntimeMetrics.awaitingData && styles.runtimeMetricWarning,
                      domRuntimeMetrics.isReceivingData === false && !domRuntimeMetrics.awaitingData
                        ? styles.runtimeMetricNegative
                        : null
                    )}
                  >
                    {formatReceivingStatus(domRuntimeMetrics)}
                  </div>
                </div>
                <div className={styles.runtimeMetric}>
                  <div className={styles.runtimeMetricLabel}>Runtime (s)</div>
                  <div className={styles.runtimeMetricValue}>
                    {formatRuntimeSeconds(domRuntimeMetrics.runtimeSeconds)}
                  </div>
                </div>
                <div className={styles.runtimeMetric}>
                  <div className={styles.runtimeMetricLabel}>Snapshots Processed</div>
                  <div className={styles.runtimeMetricValue}>
                    {formatNumber(domRuntimeMetrics.processedCount, 0)}
                  </div>
                </div>
                <div className={styles.runtimeMetric}>
                  <div className={styles.runtimeMetricLabel}>Threshold Hits</div>
                  <div className={styles.runtimeMetricValue}>
                    {formatNumber(domRuntimeMetrics.thresholdHits, 0)}
                  </div>
                </div>
                <div className={styles.runtimeMetric}>
                  <div className={styles.runtimeMetricLabel}>Buy Signals</div>
                  <div className={styles.runtimeMetricValue}>
                    {formatNumber(domRuntimeMetrics.buySignals, 0)}
                  </div>
                </div>
                <div className={styles.runtimeMetric}>
                  <div className={styles.runtimeMetricLabel}>Stop Loss Price</div>
                  <div className={styles.runtimeMetricValue}>
                    {formatStopPrice(domRuntimeMetrics.stopLossEnabled, domRuntimeMetrics.stopLossPrice)}
                  </div>
                </div>
                <div className={styles.runtimeMetric}>
                  <div className={styles.runtimeMetricLabel}>Take Profit Price</div>
                  <div className={styles.runtimeMetricValue}>
                    {formatStopPrice(
                      domRuntimeMetrics.takeProfitEnabled,
                      domRuntimeMetrics.takeProfitPrice
                    )}
                  </div>
                </div>
                <div className={styles.runtimeMetric}>
                  <div className={styles.runtimeMetricLabel}>Sell Signals</div>
                  <div className={styles.runtimeMetricValue}>
                    {formatNumber(domRuntimeMetrics.sellSignals, 0)}
                  </div>
                </div>
              </div>
              <div className={styles.runtimeLogSection}>
                <div className={styles.runtimeLogHeaderRow}>
                  <div className={styles.runtimeLogTitle}>Data Feed Log</div>
                  {runtimeLogHintText ? (
                    <div className={styles.runtimeLogHint}>{runtimeLogHintText}</div>
                  ) : null}
                </div>
                {domRuntimeMetrics.dataFeedLogs.length ? (
                  <ul className={styles.runtimeLogList}>
                    {domRuntimeMetrics.dataFeedLogs.map((log) => (
                      <li key={log.id} className={styles.runtimeLogItem}>
                        <div className={styles.runtimeLogHeader}>
                          <span
                            className={clsx(
                              styles.runtimeLogLevel,
                              RUNTIME_LOG_LEVEL_CLASS[log.tone]
                            )}
                          >
                            {log.level}
                          </span>
                          {log.timestamp ? (
                            <span className={styles.runtimeLogTimestamp}>{log.timestamp}</span>
                          ) : null}
                        </div>
                        <div className={styles.runtimeLogMessage}>{log.message || '—'}</div>
                        {log.details.length ? (
                          <dl className={styles.runtimeLogDetails}>
                            {log.details.map((detail, index) => (
                              <div
                                key={`${log.id}-detail-${index}`}
                                className={styles.runtimeLogDetail}
                              >
                                <dt className={styles.runtimeLogDetailKey}>{detail.key}</dt>
                                <dd className={styles.runtimeLogDetailValue}>{detail.value}</dd>
                              </div>
                            ))}
                          </dl>
                        ) : null}
                      </li>
                    ))}
                  </ul>
                ) : (
                  <div className={styles.emptyBody}>No records yet</div>
                )}
              </div>
            </aside>
          </div>
        ) : null}

        {activeTab === 'risk' ? (
          <div className={styles.formGrid}>
            {riskLoading ? (
              <div className={styles.formHint}>风险配置加载中...</div>
            ) : null}
            <div className={styles.formRow}>
              <label htmlFor="risk-max-position">Max Position Count</label>
              <input
                id="risk-max-position"
                type="number"
                value={riskMaxPosition}
                onChange={(event) => setRiskMaxPosition(event.target.value)}
                disabled={riskLoading || riskSaving || !strategy.id}
                placeholder="Unlimited"
              />
              <span className={styles.formHint}>留空表示不限制持仓数量。</span>
            </div>
            <div className={styles.formRow}>
              <label htmlFor="risk-loss-time">Unrealized loss duration threshold (minutes)</label>
              <input
                id="risk-loss-time"
                type="number"
                value={riskLossDuration}
                onChange={(event) => setRiskLossDuration(event.target.value)}
                disabled={riskLoading || riskSaving || !strategy.id}
                placeholder="e.g., 15"
              />
            </div>
            <div className={styles.formRow}>
              <label htmlFor="risk-loss-threshold">Unrealized loss threshold</label>
              <input
                id="risk-loss-threshold"
                type="number"
                value={riskLossThreshold}
                onChange={(event) => setRiskLossThreshold(event.target.value)}
                disabled={riskLoading || riskSaving || !strategy.id}
                placeholder="<= 0"
              />
            </div>
            <div className={styles.formRow}>
              <label>Controls</label>
              <div className={styles.toggleRow}>
                <input
                  id="risk-forbid"
                  type="checkbox"
                  checked={riskForbidPyramiding}
                  onChange={(event) => setRiskForbidPyramiding(event.target.checked)}
                  disabled={riskLoading || riskSaving || !strategy.id}
                />
                <label htmlFor="risk-forbid">禁止加仓</label>
              </div>
              <div className={styles.toggleRow}>
                <input
                  id="risk-notify"
                  type="checkbox"
                  checked={riskNotifyOnBreach}
                  onChange={(event) => setRiskNotifyOnBreach(event.target.checked)}
                  disabled={riskLoading || riskSaving || !strategy.id}
                />
                <label htmlFor="risk-notify">触发阈值时发送通知</label>
              </div>
            </div>
            <div className={styles.formActions}>
              <button
                type="button"
                onClick={() => {
                  setRiskMaxPosition(baselineRisk.maxPosition);
                  setRiskLossThreshold(baselineRisk.lossThreshold);
                  setRiskLossDuration(baselineRisk.lossDuration);
                  setRiskForbidPyramiding(baselineRisk.forbidPyramiding);
                  setRiskNotifyOnBreach(baselineRisk.notifyOnBreach);
                }}
                disabled={!riskDirty || riskLoading || riskSaving}
              >
                Reset
              </button>
              <button
                type="button"
                onClick={() => {
                  if (!strategy?.id) {
                    return;
                  }
                  const payload = {
                    strategyId: strategy.id,
                    maxPosition: parseNumericInput(riskMaxPosition),
                    lossThreshold: parseNumericInput(riskLossThreshold),
                    lossDurationMinutes: parseNumericInput(riskLossDuration),
                    forbidPyramiding: riskForbidPyramiding,
                    notifyOnBreach: riskNotifyOnBreach
                  };
                  void dispatch(saveStrategyRiskSettings(payload));
                }}
                disabled={!riskDirty || riskSaving || !strategy.id}
              >
                Save Settings
              </button>
            </div>
            <div
              className={clsx(
                styles.statusMessage,
                riskSaveSucceeded && styles.statusSuccess,
                (riskSaveFailed || riskError) && styles.statusError
              )}
            >
              {riskMessage}
            </div>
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
            <div className={styles.chartCard}>
              <div className={styles.chartHeader}>Cumulative PnL</div>
              <SparklineChart data={performanceCharts?.cumulativePnl ?? []} color="#2f80ed" />
            </div>
            <div className={styles.chartCard}>
              <div className={styles.chartHeader}>Drawdown</div>
              <SparklineChart data={performanceCharts?.drawdown ?? []} color="#eb5757" />
            </div>
            <div className={styles.chartCard}>
              <div className={styles.chartHeader}>PnL Distribution</div>
              <DistributionChart data={performanceCharts?.distribution ?? []} />
            </div>
            <div className={styles.chartCard}>
              <div className={styles.chartHeader}>Win/Loss Ratio</div>
              {performanceCharts?.winLoss?.length ? (
                <WinLossSummary data={performanceCharts.winLoss} />
              ) : (
                <div className={styles.chartPlaceholder}>暂无数据</div>
              )}
            </div>
          </div>
        ) : null}

        {activeTab === 'candles' ? (
          <div className={styles.candlesSection}>
            <div className={styles.candlesControls}>
              <label htmlFor="candles-interval">Interval</label>
              <select
                id="candles-interval"
                value={candlesInterval}
                onChange={(event) => setCandlesInterval(event.target.value)}
                disabled={!strategy?.id}
              >
                {CANDLE_INTERVAL_OPTIONS.map((option) => (
                  <option key={option.value} value={option.value}>
                    {option.label}
                  </option>
                ))}
              </select>
              <div className={styles.toggleRow}>
                <input
                  id="candles-dom"
                  type="checkbox"
                  checked={candlesIncludeDom}
                  onChange={(event) => setCandlesIncludeDom(event.target.checked)}
                  disabled={!strategy?.id}
                />
                <label htmlFor="candles-dom">DOM</label>
              </div>
              <div className={styles.toggleRow}>
                <input
                  id="candles-trend"
                  type="checkbox"
                  checked={candlesIncludeTrend}
                  onChange={(event) => setCandlesIncludeTrend(event.target.checked)}
                  disabled={!strategy?.id}
                />
                <label htmlFor="candles-trend">Trend</label>
              </div>
            </div>
            {candlesLoading ? (
              <div className={styles.chartPlaceholderLarge}>蜡烛图加载中...</div>
            ) : candlesFailed ? (
              <div className={clsx(styles.chartPlaceholderLarge, styles.statusError)}>
                {candlesError ?? '加载蜡烛图失败'}
              </div>
            ) : (
              <>
                <CandlestickChart snapshot={candlesSnapshot} />
                {candlesSnapshot?.signals?.length ? (
                  <div className={styles.candleSignals}>
                    <div className={styles.sectionHeader}>Latest Signals</div>
                    <ul>
                      {candlesSnapshot.signals.slice(-5).map((signal, index) => (
                        <li key={`${signal.timestamp}-${index}`}>
                          <span>{new Date(signal.timestamp).toLocaleString('zh-CN', { hour12: false })}</span>
                          <span>{signal.side}</span>
                          <span>{formatNumber(signal.price, 2)}</span>
                          <span>{signal.pnl == null ? '—' : formatCurrency(signal.pnl)}</span>
                        </li>
                      ))}
                    </ul>
                  </div>
                ) : null}
              </>
            )}
          </div>
        ) : null}

        {activeTab === 'calendar' ? (
          <CalendarView calendar={calendarData} />
        ) : null}
      </section>
    </div>
  );
}

export default StrategyDetailPanel;
