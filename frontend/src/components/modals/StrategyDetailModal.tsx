import { useCallback } from 'react';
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
  const handleDelete = useCallback(() => {
    if (!strategy || !onDelete) {
      return;
    }
    const confirmed = window.confirm(`确认删除策略 ${strategy.name}? 删除后不可恢复。`);
    if (!confirmed) {
      return;
    }
    onDelete(strategy.id);
  }, [onDelete, strategy]);

  return (
    <Modal
      open={open}
      onClose={onClose}
      title={strategy ? `策略详情 · ${strategy.name}` : '策略详情'}
      size="lg"
      variant="frameless"
      headerActions={
        strategy && onDelete ? (
          <button
            type="button"
            className={styles.deleteButton}
            onClick={handleDelete}
            aria-label={strategy ? `删除策略 ${strategy.name}` : '删除策略'}
          >
            删除
          </button>
        ) : undefined
      }
    >
      <StrategyDetailPanel
        strategy={strategy}
        metrics={metrics}
        performance={performance}
        fallbackMode={fallbackMode}
      />
    </Modal>
  );
}

export default StrategyDetailModal;
