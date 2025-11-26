import { useCallback } from 'react';
import { useTranslation } from '@i18n';
import Modal from './Modal';
import StrategyDetailPanel from '@features/strategies/components/StrategyDetailPanel';
import type {
  StrategyFallbackMode,
  StrategyItem,
  StrategyMetricsSnapshot,
  StrategyPerformanceSnapshot
} from '@features/dashboard/types';
import styles from './StrategyDetailModal.module.css';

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
      </div>
    </Modal>
  );
}

export default StrategyDetailModal;
