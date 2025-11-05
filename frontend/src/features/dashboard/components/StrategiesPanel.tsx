import type { KeyboardEvent as ReactKeyboardEvent, MouseEvent } from 'react';
import { useMemo, useState } from 'react';
import { formatDailyPnl, formatDailyTrades, getStrategyDailyStats } from '@features/strategies/utils/dailyStats';
import { useTranslation } from '@i18n';
import PanelCard, { PanelAction } from './PanelCard';
import styles from './StrategiesPanel.module.css';
import type {
  StrategyItem,
  StrategyMetricsSnapshot,
  StrategyPerformanceSnapshot
} from '../types';
import { DOM_KEYWORDS, KLINE_KEYWORDS, includesKeyword } from '@features/strategies/components/strategyKeywords';

interface StrategiesPanelProps {
  strategies: StrategyItem[];
  onInspect: (strategy: StrategyItem) => void;
  onEdit: (strategy: StrategyItem) => void;
  onToggle: (strategy: StrategyItem) => void;
  onCreate: () => void;
  onRefresh?: () => void;
  metricsById?: Record<string, StrategyMetricsSnapshot | null | undefined>;
  performanceById?: Record<string, StrategyPerformanceSnapshot | null | undefined>;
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
  onSelectSymbol
}: StrategiesPanelProps) {
  const { t } = useTranslation();
  const [selectedFilter, setSelectedFilter] = useState<'__ALL__' | 'DOM' | 'Bar' | 'Scanner' | 'AI'>('__ALL__');
  const statusLabelMap = buildStatusLabelMap(t);
  const modeLabelMap = buildModeLabelMap(t);
  const actions: PanelAction[] = [
    { label: t('dashboard_strategies.actions.add'), onClick: onCreate, variant: 'primary' },
    onRefresh ? { label: t('dashboard_strategies.actions.refresh'), onClick: onRefresh } : null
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

  return (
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
  );
}

export default StrategiesPanel;
