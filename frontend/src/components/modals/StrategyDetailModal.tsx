import Modal from './Modal';
import StrategyDetailPanel from '@features/strategies/components/StrategyDetailPanel';
import type {
  StrategyFallbackMode,
  StrategyItem,
  StrategyMetricsSnapshot,
  StrategyPerformanceSnapshot
} from '@features/dashboard/types';

interface StrategyDetailModalProps {
  open: boolean;
  strategy: StrategyItem | null;
  metrics: StrategyMetricsSnapshot | null;
  performance: StrategyPerformanceSnapshot | null;
  fallbackMode: StrategyFallbackMode;
  onClose: () => void;
  onRefresh?: () => void;
}

function StrategyDetailModal({
  open,
  strategy,
  metrics,
  performance,
  fallbackMode,
  onClose,
  onRefresh
}: StrategyDetailModalProps) {
  return (
    <Modal
      open={open}
      onClose={onClose}
      title={strategy ? `策略详情 · ${strategy.name}` : '策略详情'}
      subtitle="查看策略参数、绩效指标与实时运行状态"
      size="lg"
      actions={onRefresh ? [{ label: '刷新', onClick: onRefresh, variant: 'secondary' }] : undefined}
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
