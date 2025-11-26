import { useCallback, useEffect } from 'react';
import { useTranslation } from '@i18n';
import Modal from './Modal';
import StrategyDetailPanel from '@features/strategies/components/StrategyDetailPanel';
import SubscriptionStatusPanel from '@features/dashboard/components/SubscriptionStatusPanel';
import SignalTimelinePanel from '@features/dashboard/components/SignalTimelinePanel';
import ProcessingLogPanel from '@features/dashboard/components/ProcessingLogPanel';
import type {
  StrategyFallbackMode,
  StrategyItem,
  StrategyMetricsSnapshot,
  StrategyPerformanceSnapshot
} from '@features/dashboard/types';
import styles from './StrategyDetailModal.module.css';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import { loadStrategyTelemetry } from '@store/thunks/strategies';

interface StrategyTelemetrySectionProps {
  strategyId: string | null;
  open: boolean;
}

export function StrategyTelemetrySection({ strategyId, open }: StrategyTelemetrySectionProps) {
  const dispatch = useAppDispatch();

  const subscriptionStatusEntries = useAppSelector((state) => {
    return strategyId ? state.strategies.subscriptionStatuses[strategyId] ?? [] : [];
  });
  const subscriptionStatus = useAppSelector((state) => {
    return strategyId ? state.strategies.subscriptionStatusesStatus[strategyId] ?? 'idle' : 'idle';
  });
  const signalTimeline = useAppSelector((state) => {
    return strategyId ? state.strategies.signalTimeline[strategyId] ?? [] : [];
  });
  const signalTimelineStatus = useAppSelector((state) => {
    return strategyId ? state.strategies.signalTimelineStatus[strategyId] ?? 'idle' : 'idle';
  });
  const processingLog = useAppSelector((state) => {
    return strategyId ? state.strategies.processingLog[strategyId] ?? [] : [];
  });
  const processingLogStatus = useAppSelector((state) => {
    return strategyId ? state.strategies.processingLogStatus[strategyId] ?? 'idle' : 'idle';
  });
  const telemetryRefreshedAt = useAppSelector((state) => {
    return strategyId ? state.strategies.telemetryRefreshedAt[strategyId] ?? null : null;
  });

  useEffect(() => {
    if (!open || !strategyId) {
      return;
    }
    dispatch(loadStrategyTelemetry({ strategyId })).catch(() => undefined);
  }, [dispatch, open, strategyId]);

  const handleRefreshTelemetry = useCallback(() => {
    if (!strategyId) {
      return;
    }
    void dispatch(loadStrategyTelemetry({ strategyId }));
  }, [dispatch, strategyId]);

  if (!strategyId) {
    return null;
  }

  return (
    <div className={styles.telemetryGrid}>
      <SubscriptionStatusPanel
        entries={subscriptionStatusEntries}
        status={subscriptionStatus}
        refreshedAt={telemetryRefreshedAt}
        onRefresh={handleRefreshTelemetry}
      />
      <SignalTimelinePanel
        entries={signalTimeline}
        status={signalTimelineStatus}
        onRefresh={handleRefreshTelemetry}
      />
      <ProcessingLogPanel
        entries={processingLog}
        status={processingLogStatus}
        onRefresh={handleRefreshTelemetry}
      />
    </div>
  );
}

interface StrategyDetailModalProps {
  open: boolean;
  strategy: StrategyItem | null;
  metrics: StrategyMetricsSnapshot | null;
  performance: StrategyPerformanceSnapshot | null;
  fallbackMode: StrategyFallbackMode;
  onClose: () => void;
  onDelete?: (strategyId: string) => void;
}

function StrategyDetailModal({
  open,
  strategy,
  metrics,
  performance,
  fallbackMode,
  onClose,
  onDelete
}: StrategyDetailModalProps) {
  const { t } = useTranslation();
  const strategyId = strategy?.id ?? null;
  const handleDelete = useCallback(() => {
    if (!strategy || !onDelete) {
      return;
    }
    const confirmed = window.confirm(
      t('modals.strategy_detail.confirm_delete', { name: strategy.name })
    );
    if (!confirmed) {
      return;
    }
    onDelete(strategy.id);
  }, [onDelete, strategy, t]);

  return (
    <Modal
      open={open}
      onClose={onClose}
      title={
        strategy
          ? t('modals.strategy_detail.title_with_name', { name: strategy.name })
          : t('modals.strategy_detail.title')
      }
      size="lg"
      variant="frameless"
      headerActions={
        strategy && onDelete ? (
          <button
            type="button"
            className={styles.deleteButton}
            onClick={handleDelete}
            aria-label={
              strategy
                ? t('modals.strategy_detail.actions.delete_aria', { name: strategy.name })
                : t('modals.strategy_detail.actions.delete_aria_generic')
            }
          >
            {t('modals.strategy_detail.actions.delete')}
          </button>
        ) : undefined
      }
    >
      <div className={styles.content}>
        <StrategyDetailPanel
          strategy={strategy}
          metrics={metrics}
          performance={performance}
          fallbackMode={fallbackMode}
        />
        <StrategyTelemetrySection strategyId={strategyId} open={open} />
      </div>
    </Modal>
  );
}

export default StrategyDetailModal;
