import type { KeyboardEvent as ReactKeyboardEvent, MouseEvent } from 'react';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { formatDailyPnl, formatDailyTrades, getStrategyDailyStats } from '@features/strategies/utils/dailyStats';
import { useTranslation } from '@i18n';
import PanelCard, { PanelAction } from './PanelCard';
import StrategyPerformanceModal from '@features/strategies/components/StrategyPerformanceModal';
import styles from './StrategiesPanel.module.css';
import type {
  StrategyItem,
  StrategyMetricsSnapshot,
  StrategyPerformanceSnapshot,
  StrategyRuntimeDetail
} from '../types';
import { DOM_KEYWORDS, KLINE_KEYWORDS, includesKeyword } from '@features/strategies/components/strategyKeywords';
import { buildDomRuntimeMetrics, buildKlineRuntimeMetrics } from '@features/strategies/components/runtimeMetrics';
import { DEFAULT_MARKET_TIMEZONE, formatWithTimezone } from '../../../utils/timezone.js';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import { resyncStrategySubscription } from '@store/thunks/strategies';
import { addToast } from '@store/slices/toastSlice';
 
import type { RequestStatus } from '@store/slices/strategiesSlice';

interface StrategiesPanelResyncController {
  statusById: Record<string, RequestStatus>;
  errorById: Record<string, string | undefined>;
  resync: (strategy: StrategyItem) => Promise<void>;
}

function useStrategiesResyncController(): StrategiesPanelResyncController {
  const dispatch = useAppDispatch();
  const subscriptionResyncStatus = useAppSelector((state) => state.strategies.subscriptionResyncStatus);
  const subscriptionResyncError = useAppSelector((state) => state.strategies.subscriptionResyncError);
  const subscriptionResyncErrorRef = useRef(subscriptionResyncError);

  useEffect(() => {
    subscriptionResyncErrorRef.current = subscriptionResyncError;
  }, [subscriptionResyncError]);

  const handleResync = useCallback<StrategiesPanelResyncController['resync']>(
    async (strategy: StrategyItem) => {
      try {
        const result = await dispatch(resyncStrategySubscription({ strategyId: strategy.id })).unwrap();
        if (result.refreshed) {
          dispatch(
            addToast({
              message: result.message ?? `${strategy.name ?? '策略'}订阅已重新同步`,
              variant: 'success',
              preventDuplicates: true
            })
          );
        } else {
          const message =
            result.message ??
            subscriptionResyncErrorRef.current?.[strategy.id] ??
            `${strategy.name ?? '策略'}订阅状态未更新，请稍后重试`;
          dispatch(
            addToast({
              message,
              variant: 'error',
              preventDuplicates: true
            })
          );
        }
      } catch (error) {
        const message =
          typeof error === 'string'
            ? error
            : error instanceof Error && error.message
            ? error.message
            : `${strategy.name ?? '策略'}订阅重新同步失败`;
        dispatch(
          addToast({
            message,
            variant: 'error',
            preventDuplicates: true
          })
        );
      }
    },
    [dispatch]
  );

  return {
    statusById: subscriptionResyncStatus,
    errorById: subscriptionResyncError,
    resync: handleResync
  };
}

interface StrategiesPanelProps {
  strategies: StrategyItem[];
  onInspect: (strategy: StrategyItem) => void;
  onEdit: (strategy: StrategyItem) => void;
  onToggle: (strategy: StrategyItem) => void;
  onCreate: () => void;
  onRefresh?: () => void;
  metricsById?: Record<string, StrategyMetricsSnapshot | null | undefined>;
  performanceById?: Record<string, StrategyPerformanceSnapshot | null | undefined>;
  runtimeById?: Record<string, StrategyRuntimeDetail | null | undefined>;
  onSelectSymbol?: (symbol: string) => void;
}

const statusClassMap: Record<StrategyItem['status'], string> = {
  running: styles.statusRunning,
  stopped: styles.statusStopped,
  error: styles.statusError,
  starting: styles.statusStarting
};

const buildStatusLabelMap = (t: (key: string) => string): Record<StrategyItem['status'], string> => ({
  running: t('dashboard_strategies.card.status.running'),
  stopped: t('dashboard_strategies.card.status.stopped'),
  error: t('dashboard_strategies.card.status.error'),
  starting: t('dashboard_strategies.card.status.starting')
});

const buildModeLabelMap = (t: (key: string) => string): Record<StrategyItem['mode'], string> => ({
  live: t('dashboard_strategies.card.mode.live'),
  paper: t('dashboard_strategies.card.mode.paper'),
  backtest: t('dashboard_strategies.card.mode.backtest')
});

const normalizeIntervalText = (value: unknown): string | null => {
  if (typeof value === 'number' && Number.isFinite(value) && value > 0) {
    return value % 60 === 0 ? `${Math.floor(value / 60)}m` : `${value}s`;
  }
  if (typeof value === 'string') {
    const text = value.trim().toLowerCase();
    if (!text) return null;
    let m = text.match(/^([0-9]+)\s*m(?:in(?:ute)?s?)?$/);
    if (m) return `${Number(m[1])}m`;
    m = text.match(/^([0-9]+)\s*s(?:ec(?:ond)?s?)?$/);
    if (m) return `${Number(m[1])}s`;
    m = text.match(/^([0-9]+)\s*h(?:our)?s?$/);
    if (m) return `${Number(m[1])}h`;
    m = text.match(/^(?:bar|candle|kline)[_\-\s]?([0-9]+)m$/);
    if (m) return `${Number(m[1])}m`;
    m = text.match(/^pt([0-9]+)m$/);
    if (m) return `${Number(m[1])}m`;
    m = text.match(/^pt([0-9]+)s$/);
    if (m) return `${Number(m[1])}s`;
    m = text.match(/^([0-9]+)$/);
    if (m) {
      const n = Number(m[1]);
      if (Number.isFinite(n) && n > 0) return n % 60 === 0 ? `${Math.floor(n / 60)}m` : `${n}s`;
    }
    m = text.match(/^([0-9]+)m$/);
    if (m) return `${Number(m[1])}m`;
    m = text.match(/^([0-9]+)s$/);
    if (m) return `${Number(m[1])}s`;
  }
  return null;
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
  runtimeById,
  onSelectSymbol
}: StrategiesPanelProps) {
  const { t } = useTranslation();
  const [performanceOpen, setPerformanceOpen] = useState<boolean>(false);
  const [selectedFilter, setSelectedFilter] = useState<'__ALL__' | 'DOM' | 'Bar' | 'Scanner' | 'AI'>('__ALL__');
  const { statusById: subscriptionResyncStatus, resync } = useStrategiesResyncController();
  const statusLabelMap = buildStatusLabelMap(t);
  const modeLabelMap = buildModeLabelMap(t);
  const actions: PanelAction[] = [
    { label: t('dashboard_strategies.actions.add'), onClick: onCreate, variant: 'primary' },
    onRefresh ? { label: t('dashboard_strategies.actions.refresh'), onClick: onRefresh } : null,
    { label: '绩效', onClick: () => setPerformanceOpen(true) }
  ].filter(Boolean) as PanelAction[];

  const resolveStrategyKind = (strategy: StrategyItem): 'DOM' | 'Bar' | 'Scanner' | 'AI' | null => {
    if (typeof strategy.isKlineStrategy === 'boolean') {
      return strategy.isKlineStrategy ? 'Bar' : 'DOM';
    }
    const candidates: string[] = [];
    if (typeof strategy.templateId === 'string') candidates.push(strategy.templateId);
    if (typeof strategy.dataSource === 'string') candidates.push(strategy.dataSource);
    if (typeof strategy.filePath === 'string') candidates.push(strategy.filePath);
    if (Array.isArray(strategy.tags)) {
      candidates.push(
        ...strategy.tags.filter((tag): tag is string => typeof tag === 'string' && !!tag.trim())
      );
    }
    for (const raw of candidates) {
      const normalized = raw.trim().toLowerCase();
      if (!normalized) continue;
      if (includesKeyword(normalized, DOM_KEYWORDS)) return 'DOM';
      if (includesKeyword(normalized, KLINE_KEYWORDS)) return 'Bar';
      if (normalized.includes('scanner')) return 'Scanner';
      if (normalized.includes('ai') || normalized.includes('ml') || normalized.includes('model')) return 'AI';
    }
    return null;
  };

  const visibleStrategies = useMemo(() => {
    if (selectedFilter === '__ALL__') {
      return strategies;
    }
    return strategies.filter((strategy) => resolveStrategyKind(strategy) === selectedFilter);
  }, [strategies, selectedFilter]);

  const DISPLAY_LOCALE = 'zh-CN';
  const formatTimestamp = (value: string | null | undefined): string => {
    if (!value) {
      return '—';
    }
    const formatted = formatWithTimezone(
      value,
      {
        hour: '2-digit',
        minute: '2-digit',
        second: '2-digit'
      },
      DISPLAY_LOCALE,
      DEFAULT_MARKET_TIMEZONE
    );
    return formatted ?? value;
  };
  const formatPrice = (value: number | null | undefined): string => {
    if (value === null || value === undefined || Number.isNaN(value)) return '—';
    const abs = Math.abs(value);
    const maximumFractionDigits = abs >= 100 ? 0 : abs >= 10 ? 1 : abs >= 1 ? 2 : 3;
    return value.toLocaleString(DISPLAY_LOCALE, { minimumFractionDigits: 0, maximumFractionDigits });
  };

  return (
    <>
      <PanelCard
      title={t('dashboard_strategies.title')}
      actions={actions}
      headerMeta={
        <div className={styles.headerControls}>
          <div className={styles.filterTags}>
            <button
              type="button"
              className={`${styles.tag} ${selectedFilter === '__ALL__' ? styles.tagSelected : ''}`}
              onClick={() => setSelectedFilter('__ALL__')}
            >
              {t('strategies.filters.all')}
            </button>
            {['DOM', 'Bar', 'Scanner', 'AI'].map((label) => (
              <button
                key={label}
                type="button"
                className={`${styles.tag} ${selectedFilter === (label as 'DOM' | 'Bar' | 'Scanner' | 'AI') ? styles.tagSelected : ''}`}
                onClick={() => setSelectedFilter(label as 'DOM' | 'Bar' | 'Scanner' | 'AI')}
              >
                {label}
              </button>
            ))}
          </div>
        </div>
      }
    >
      {visibleStrategies.length === 0 ? (
        <div className={styles.empty}>{t('dashboard_strategies.empty')}</div>
      ) : (
        <div className={styles.grid}>
          {visibleStrategies.map((strategy) => {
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

            const runtime: StrategyRuntimeDetail | null = (runtimeById?.[strategy.id] ?? null) as StrategyRuntimeDetail | null;
            const normalizedTemplateId =
              typeof strategy.templateId === 'string'
                ? strategy.templateId.trim().toLowerCase()
                : null;
            const strategyKind = resolveStrategyKind(strategy);
            const domMetrics = strategyKind === 'DOM' ? buildDomRuntimeMetrics(runtime) : null;
            const klineMetrics =
              strategyKind === 'Bar'
                ? buildKlineRuntimeMetrics(runtime, normalizedTemplateId)
                : null;
            const stopLevels = (runtime?.snapshot?.stop_levels ?? null) as Record<string, unknown> | null;
            const tpRuntime = typeof stopLevels?.['take_profit_price'] === 'number' ? (stopLevels?.['take_profit_price'] as number) : null;
            const slRuntime = typeof stopLevels?.['stop_loss_price'] === 'number' ? (stopLevels?.['stop_loss_price'] as number) : null;
            const metricsRecord = metricsById?.[strategy.id]?.metrics as Record<string, unknown> | undefined;
            const metricsFromItem = strategy.metricsSnapshot?.metrics as Record<string, unknown> | undefined;
            const perfSummary = strategy.performanceSnapshot?.summary as Record<string, unknown> | undefined;
            const toNum = (v: unknown): number | null => {
              if (typeof v === 'number' && Number.isFinite(v)) return v;
              if (typeof v === 'string') {
                const n = Number(v);
                return Number.isFinite(n) ? n : null;
              }
              return null;
            };
            const tpCandidates: Array<unknown> = [
              metricsRecord?.['take_profit_price'],
              metricsRecord?.['tp_price'],
              metricsFromItem?.['take_profit_price'],
              metricsFromItem?.['tp_price'],
              perfSummary?.['take_profit_price'],
              perfSummary?.['tp_price']
            ];
            let tpFallback: number | null = null;
            for (const v of tpCandidates) {
              const num = toNum(v);
              if (num !== null) { tpFallback = num; break; }
            }
            const slCandidates: Array<unknown> = [
              metricsRecord?.['stop_loss_price'],
              metricsRecord?.['sl_price'],
              metricsFromItem?.['stop_loss_price'],
              metricsFromItem?.['sl_price'],
              perfSummary?.['stop_loss_price'],
              perfSummary?.['sl_price']
            ];
            let slFallback: number | null = null;
            for (const v of slCandidates) {
              const num = toNum(v);
              if (num !== null) { slFallback = num; break; }
            }
            const hasSubscriptionData = !!(domMetrics || klineMetrics);
            const receivingInfo = (() => {
              // Desired format: "Dom/Bar: On/Off/Linking"
              const makeLabel = (kind: 'DOM' | 'Bar' | 'Scanner' | 'AI' | null): string => {
                if (kind === 'DOM') return 'Dom';
                if (kind === 'Bar') return 'Bar';
                return '';
              };

              const label = makeLabel(strategyKind);
              if (domMetrics) {
                const status: 'On' | 'Off' | 'Linking' =
                  domMetrics.isReceivingData === true
                    ? 'On'
                    : domMetrics.awaitingData
                    ? 'Linking'
                    : 'Off';
                return { label, status } as const;
              }

              if (klineMetrics) {
                const sub = klineMetrics.phases.find((p) => p.key === 'subscription');
                const tone = sub?.statusTone ?? null;
                let status: 'On' | 'Off' | 'Linking';
                if (tone === 'success') {
                  status = 'On';
                } else if (tone === 'error' || tone === 'warning') {
                  status = 'Off';
                } else {
                  status = 'Linking';
                }
                return { label, status } as const;
              }

              return { label: label || '—', status: 'Off' as const };
            })();
            const receivingStatusText = `${receivingInfo.label}: ${receivingInfo.status}`;
            const receivingStatusClass =
              receivingInfo.status === 'On'
                ? styles.runtimeStatusOn
                : receivingInfo.status === 'Off'
                ? styles.runtimeStatusOff
                : styles.runtimeStatusLinking;
            const runtimeRefreshedAt = runtime?.snapshot?.refreshedAt ?? null;
            const resyncStatus = subscriptionResyncStatus?.[strategy.id] ?? 'idle';
            const resyncPending = resyncStatus === 'loading';

            const handleRuntimeResync = async (event: MouseEvent<HTMLButtonElement>) => {
              event.stopPropagation();
              if (resyncPending) {
                return;
              }
              await resync(strategy);
            };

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
                        {(() => {
                          const base = strategy.symbol ?? '';
                          const runtimeSnapshot = runtime?.snapshot as Record<string, unknown> | null | undefined;
                          const summary = runtimeSnapshot?.summary as Record<string, unknown> | undefined;
                          const dataPush = runtimeSnapshot?.data_push as Record<string, unknown> | undefined;
                          const subscription = runtimeSnapshot?.subscription as Record<string, unknown> | undefined;

                          const metricsRecord = metricsById?.[strategy.id]?.metrics as Record<string, unknown> | undefined;
                          const metricsFromItem = strategy.metricsSnapshot?.metrics as Record<string, unknown> | undefined;

                          const fromParametersInterval = Array.isArray(strategy.parameters)
                            ? (strategy.parameters.find((p) => p?.name === 'interval')?.value as string | null)
                            : null;
                          const fromParametersTimeframe = Array.isArray(strategy.parameters)
                            ? (strategy.parameters.find((p) => p?.name === 'timeframe')?.value as string | null)
                            : null;
                          const fromParametersBarMinutes = Array.isArray(strategy.parameters)
                            ? (strategy.parameters.find((p) => p?.name === 'barMinutes' || p?.name === 'bar_minutes')?.value as number | string | null)
                            : null;
                          const fromParametersIntervalSeconds = Array.isArray(strategy.parameters)
                            ? (strategy.parameters.find((p) => p?.name === 'intervalSeconds')?.value as number | string | null)
                            : null;

                          const candidates: Array<unknown> = [
                            klineMetrics?.intervalLabel,
                            klineMetrics?.interval,
                            summary?.['interval_label'],
                            summary?.['interval'],
                            summary?.['candle_interval'],
                            summary?.['kline_interval'],
                            summary?.['timeframe'],
                            dataPush?.['interval_label'],
                            dataPush?.['interval'],
                            dataPush?.['subscription_interval'],
                            dataPush?.['timeframe'],
                            subscription?.['interval_label'],
                            subscription?.['interval'],
                            subscription?.['subscription_interval'],
                            subscription?.['timeframe'],
                            metricsRecord?.['interval_label'],
                            metricsRecord?.['interval'],
                            metricsRecord?.['candle_interval'],
                            metricsRecord?.['subscription_interval'],
                            metricsRecord?.['timeframe'],
                            metricsFromItem?.['interval_label'],
                            metricsFromItem?.['interval'],
                            metricsFromItem?.['candle_interval'],
                            metricsFromItem?.['subscription_interval'],
                            metricsFromItem?.['timeframe'],
                            fromParametersInterval,
                            fromParametersTimeframe
                          ];
                          let interval: string | null = null;
                          for (const v of candidates) {
                            const normalized = normalizeIntervalText(v);
                            if (normalized) {
                              interval = normalized;
                              break;
                            }
                            if (typeof v === 'string') {
                              const trimmed = v.trim();
                              if (trimmed) {
                                interval = trimmed;
                                break;
                              }
                            }
                          }
                          if (!interval) {
                            const minutesCandidates: Array<unknown> = [
                              metricsRecord?.['bar_minutes'],
                              summary?.['bar_minutes'],
                              dataPush?.['bar_minutes'],
                              subscription?.['bar_minutes'],
                              fromParametersBarMinutes
                            ];
                            minutesCandidates.push(metricsFromItem?.['bar_minutes']);
                            for (const mv of minutesCandidates) {
                              if (typeof mv === 'number' && Number.isFinite(mv) && mv > 0) {
                                interval = `${mv}m`;
                                break;
                              }
                              if (typeof mv === 'string') {
                                const trimmed = mv.trim();
                                if (!trimmed) continue;
                                const asNum = Number(trimmed);
                                if (Number.isFinite(asNum) && asNum > 0) {
                                  interval = `${asNum}m`;
                                  break;
                                }
                              }
                            }
                          }
                          if (!interval) {
                            const secondsCandidates: Array<unknown> = [
                              metricsRecord?.['intervalSeconds'],
                              summary?.['intervalSeconds'],
                              dataPush?.['intervalSeconds'],
                              subscription?.['intervalSeconds'],
                              fromParametersIntervalSeconds
                            ];
                            secondsCandidates.push(metricsFromItem?.['intervalSeconds']);
                            for (const sv of secondsCandidates) {
                              const toNum = (v: unknown): number | null => {
                                if (typeof v === 'number' && Number.isFinite(v)) return v;
                                if (typeof v === 'string') {
                                  const n = Number(v.trim());
                                  return Number.isFinite(n) ? n : null;
                                }
                                return null;
                              };
                              const val = toNum(sv);
                              if (val && val > 0) {
                                if (val % 60 === 0) {
                                  interval = `${val / 60}m`;
                                } else {
                                  interval = `${val}s`;
                                }
                                break;
                              }
                            }
                          }
                          if (!interval) {
                            const stageCache = (summary?.['stage_cache'] ?? summary?.['stages']) as unknown;
                            const toStageMinutes = (entry: unknown): number | null => {
                              if (!entry || typeof entry !== 'object') return null;
                              const rec = entry as Record<string, unknown>;
                              const min = rec['minutes'];
                              if (typeof min === 'number' && Number.isFinite(min) && min > 0) return min;
                              if (typeof min === 'string') {
                                const n = Number(min.trim());
                                return Number.isFinite(n) && n > 0 ? n : null;
                              }
                              return null;
                            };
                            if (stageCache && typeof stageCache === 'object') {
                              const entries: Array<[string, unknown]> = Object.entries(stageCache as Record<string, unknown>);
                              let candidateMinutes: number | null = null;
                              for (const [key, value] of entries) {
                                const mv = toStageMinutes(value);
                                if (mv && mv > 0) {
                                  candidateMinutes = mv;
                                  break;
                                }
                                if (typeof key === 'string') {
                                  const m = key.match(/ORB(\d+)/i);
                                  if (m && m[1]) {
                                    const num = Number(m[1]);
                                    if (Number.isFinite(num) && num > 0) {
                                      candidateMinutes = num;
                                      break;
                                    }
                                  }
                                }
                              }
                              if (candidateMinutes && candidateMinutes > 0) {
                                interval = `${candidateMinutes}m`;
                              }
                            }
                          }
                          const isBarDisplay = strategyKind === 'Bar' || Boolean(interval);
                          return isBarDisplay && interval ? `${base}-${interval}` : base;
                        })()}
                      </button>
                      <span className={styles.mode}>
                        {(() => {
                            const runtimeSnapshot = runtime?.snapshot as Record<string, unknown> | null | undefined;
                            const summary = runtimeSnapshot?.summary as Record<string, unknown> | undefined;
                            const dataPush = runtimeSnapshot?.data_push as Record<string, unknown> | undefined;
                            const subscription = runtimeSnapshot?.subscription as Record<string, unknown> | undefined;
                            const metricsRecord = metricsById?.[strategy.id]?.metrics as Record<string, unknown> | undefined;
                            const metricsFromItem = strategy.metricsSnapshot?.metrics as Record<string, unknown> | undefined;
                            const fromParametersInterval = Array.isArray(strategy.parameters)
                              ? (strategy.parameters.find((p) => p?.name === 'interval')?.value as string | null)
                              : null;
                            const fromParametersTimeframe = Array.isArray(strategy.parameters)
                              ? (strategy.parameters.find((p) => p?.name === 'timeframe')?.value as string | null)
                              : null;
                            const fromParametersBarMinutes = Array.isArray(strategy.parameters)
                              ? (strategy.parameters.find((p) => p?.name === 'barMinutes' || p?.name === 'bar_minutes')?.value as number | string | null)
                              : null;
                            const fromParametersIntervalSeconds = Array.isArray(strategy.parameters)
                              ? (strategy.parameters.find((p) => p?.name === 'intervalSeconds')?.value as number | string | null)
                              : null;

                            const candidates: Array<unknown> = [
                              klineMetrics?.intervalLabel,
                              klineMetrics?.interval,
                              summary?.['interval_label'],
                              summary?.['interval'],
                              summary?.['candle_interval'],
                              summary?.['kline_interval'],
                              summary?.['timeframe'],
                              dataPush?.['interval_label'],
                              dataPush?.['interval'],
                              dataPush?.['subscription_interval'],
                              dataPush?.['timeframe'],
                              subscription?.['interval_label'],
                              subscription?.['interval'],
                              subscription?.['subscription_interval'],
                              subscription?.['timeframe'],
                              metricsRecord?.['interval_label'],
                              metricsRecord?.['interval'],
                              metricsRecord?.['candle_interval'],
                              metricsRecord?.['subscription_interval'],
                              metricsRecord?.['timeframe'],
                              metricsFromItem?.['interval_label'],
                              metricsFromItem?.['interval'],
                              metricsFromItem?.['candle_interval'],
                              metricsFromItem?.['subscription_interval'],
                              metricsFromItem?.['timeframe'],
                              fromParametersInterval,
                              fromParametersTimeframe
                            ];

                            let label: string | null = null;
                            for (const v of candidates) {
                              const normalized = normalizeIntervalText(v);
                              if (normalized) {
                                label = normalized;
                                break;
                              }
                              if (typeof v === 'string') {
                                const trimmed = v.trim();
                                if (trimmed) {
                                  label = trimmed;
                                  break;
                                }
                              }
                            }

                            if (!label) {
                              const minutesCandidates: Array<unknown> = [
                                metricsRecord?.['bar_minutes'],
                                summary?.['bar_minutes'],
                                dataPush?.['bar_minutes'],
                                subscription?.['bar_minutes'],
                                fromParametersBarMinutes,
                                metricsFromItem?.['bar_minutes']
                              ];
                              for (const mv of minutesCandidates) {
                                if (typeof mv === 'number' && Number.isFinite(mv) && mv > 0) {
                                  label = `${mv}m`;
                                  break;
                                }
                                if (typeof mv === 'string') {
                                  const trimmed = mv.trim();
                                  if (!trimmed) continue;
                                  const asNum = Number(trimmed);
                                  if (Number.isFinite(asNum) && asNum > 0) {
                                    label = `${asNum}m`;
                                    break;
                                  }
                                }
                              }
                            }

                            if (!label) {
                              const secondsCandidates: Array<unknown> = [
                                metricsRecord?.['intervalSeconds'],
                                summary?.['intervalSeconds'],
                                dataPush?.['intervalSeconds'],
                                subscription?.['intervalSeconds'],
                                fromParametersIntervalSeconds,
                                metricsFromItem?.['intervalSeconds']
                              ];
                              for (const sv of secondsCandidates) {
                                const toNum = (v: unknown): number | null => {
                                  if (typeof v === 'number' && Number.isFinite(v)) return v;
                                  if (typeof v === 'string') {
                                    const n = Number(v.trim());
                                    return Number.isFinite(n) ? n : null;
                                  }
                                  return null;
                                };
                                const val = toNum(sv);
                                if (val && val > 0) {
                                  label = val % 60 === 0 ? `${val / 60}m` : `${val}s`;
                                  break;
                                }
                              }
                            }

                            if (!label) {
                              const stageCache = (summary?.['stage_cache'] ?? summary?.['stages']) as unknown;
                              const toStageMinutes = (entry: unknown): number | null => {
                                if (!entry || typeof entry !== 'object') return null;
                                const rec = entry as Record<string, unknown>;
                                const min = rec['minutes'];
                                if (typeof min === 'number' && Number.isFinite(min) && min > 0) return min;
                                if (typeof min === 'string') {
                                  const n = Number(min.trim());
                                  return Number.isFinite(n) && n > 0 ? n : null;
                                }
                                return null;
                              };
                              if (stageCache && typeof stageCache === 'object') {
                                const entries: Array<[string, unknown]> = Object.entries(stageCache as Record<string, unknown>);
                                let candidateMinutes: number | null = null;
                                for (const [key, value] of entries) {
                                  const mv = toStageMinutes(value);
                                  if (mv && mv > 0) {
                                    candidateMinutes = mv;
                                    break;
                                  }
                                  if (typeof key === 'string') {
                                    const m = key.match(/ORB(\d+)/i);
                                    if (m && m[1]) {
                                      const num = Number(m[1]);
                                      if (Number.isFinite(num) && num > 0) {
                                        candidateMinutes = num;
                                        break;
                                      }
                                    }
                                  }
                                }
                                if (candidateMinutes && candidateMinutes > 0) {
                                  label = `${candidateMinutes}m`;
                                }
                              }
                            }

                            return label ?? modeLabelMap[strategy.mode];
                        })()}
                      </span>
                    </div>
                  </div>
                  <span className={`${styles.statusBadge} ${statusClass}`}>{statusLabel}</span>
                </div>
                <div className={styles.metrics}>
                  <div className={styles.metricItem}>
                    <span className={styles.metricLabel}>{t('dashboard_strategies.card.metrics.daily_pnl')}</span>
                    <span className={`${styles.metricValue} ${pnlClass}`}>
                      {formatDailyPnl(dailyPnl)}
                    </span>
                  </div>
                  <div className={styles.metricItem}>
                    <span className={styles.metricLabel}>{t('dashboard_strategies.card.metrics.daily_trades')}</span>
                    <span className={styles.metricValue}>{formatDailyTrades(dailyTrades)}</span>
                  </div>
                </div>
                <div className={styles.runtimeRow}>
                  {hasSubscriptionData && (
                    receivingInfo.status === 'Off' ? (
                      <button
                        type="button"
                        className={`${styles.runtimeLabel} ${styles.runtimeStatusButton} ${receivingStatusClass}`}
                        onClick={handleRuntimeResync}
                        disabled={resyncPending}
                      >
                        {resyncPending ? t('strategies.runtime.ui.refreshing') : receivingStatusText}
                      </button>
                    ) : (
                      <span className={`${styles.runtimeLabel} ${receivingStatusClass}`}>
                        {receivingStatusText}
                      </span>
                    )
                  )}
                  <span className={styles.runtimeTime}>@ {formatTimestamp(runtimeRefreshedAt)}</span>
                </div>
                <div className={styles.actionsRow}>
                  <div style={{ display: 'flex', flexDirection: 'column', marginRight: 'auto' }}>
                    {(() => {
                      const tp = (domMetrics?.takeProfitPrice ?? tpRuntime ?? tpFallback) ?? null;
                      const sl = (domMetrics?.stopLossPrice ?? slRuntime ?? slFallback) ?? null;
                      return (
                        <>
                          <span>
                            TP：<span className={`${styles.metricValue} ${styles.valuePositive}`}>{formatPrice(tp)}</span>
                          </span>
                          <span>
                            SL：<span className={`${styles.metricValue} ${styles.valueNegative}`}>{formatPrice(sl)}</span>
                          </span>
                        </>
                      );
                    })()}
                  </div>
                  <div className={styles.actionButtonsColumn}>
                    <button
                      type="button"
                      className={`${styles.actionButton} ${styles.subtleButton}`}
                      onClick={handleEdit}
                    >
                      {t('dashboard_strategies.card.actions.edit')}
                    </button>
                    <button
                      type="button"
                      className={`${styles.actionButton} ${styles.primaryButton}`}
                      onClick={handleToggle}
                    >
                      {strategy.status === 'running' ? t('dashboard_strategies.card.actions.stop') : t('dashboard_strategies.card.actions.start')}
                    </button>
                  </div>
                </div>
              </div>
            );
          })}
        </div>
      )}
      </PanelCard>
      <StrategyPerformanceModal open={performanceOpen} onClose={() => setPerformanceOpen(false)} />
    </>
  );
}

export default StrategiesPanel;
