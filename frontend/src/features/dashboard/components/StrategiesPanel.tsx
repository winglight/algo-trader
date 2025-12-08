import type { KeyboardEvent as ReactKeyboardEvent, MouseEvent } from 'react';
import { useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react';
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
import { ReactReduxContext } from 'react-redux';
import type { RequestStatus } from '@store/slices/strategiesSlice';

interface StrategiesPanelResyncController {
  statusById: Record<string, RequestStatus>;
  errorById: Record<string, string | undefined>;
  resync: (strategy: StrategyItem) => Promise<void>;
}

const noopResync: StrategiesPanelResyncController['resync'] = async () => {};

function useStrategiesResyncController(): StrategiesPanelResyncController {
  const reduxContext = useContext(ReactReduxContext);

  if (!reduxContext) {
    return {
      statusById: {},
      errorById: {},
      resync: noopResync
    };
  }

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
  const { statusById: subscriptionResyncStatus, errorById: subscriptionResyncError, resync } =
    useStrategiesResyncController();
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
            const resyncError = subscriptionResyncError?.[strategy.id];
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
                        {strategy.symbol}
                      </button>
                      <span className={styles.mode}>{modeLabelMap[strategy.mode]}</span>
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
