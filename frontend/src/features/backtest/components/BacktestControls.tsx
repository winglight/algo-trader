import type { BacktestRunStatus } from '../types';

export interface BacktestControlsProps {
  status: BacktestRunStatus | null;
  onPause: () => void;
  onResume: () => void;
  onCancel: () => void;
  disabled?: boolean;
}

const ACTION_LABELS: Partial<Record<BacktestRunStatus, string>> = {
  running: '暂停',
  paused: '恢复',
  pending: '取消',
  completed: '重新运行'
};

export function BacktestControls({ status, onPause, onResume, onCancel, disabled }: BacktestControlsProps) {
  const normalizedStatus = status ?? 'pending';
  const canPause = normalizedStatus === 'running';
  const canResume = normalizedStatus === 'paused';
  const canCancel = normalizedStatus === 'running' || normalizedStatus === 'pending';

  return (
    <div data-testid="backtest-controls">
      <h3>执行控制</h3>
      <p>
        当前状态：<strong>{status ?? '未知'}</strong>
      </p>
      <div style={{ display: 'flex', gap: 8 }}>
        <button type="button" onClick={onPause} disabled={disabled || !canPause}>
          暂停
        </button>
        <button type="button" onClick={onResume} disabled={disabled || !canResume}>
          恢复
        </button>
        <button type="button" onClick={onCancel} disabled={disabled || !canCancel}>
          取消
        </button>
      </div>
      <p>{ACTION_LABELS[normalizedStatus] ?? '管理回测状态'}</p>
    </div>
  );
}

export default BacktestControls;
