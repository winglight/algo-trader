import styles from './BacktestDashboard.module.css';
import type { BacktestPlaybackStatus, BacktestRunStatus } from '../types';

export interface BacktestControlsProps {
  status: BacktestRunStatus | null;
  playbackStatus: BacktestPlaybackStatus;
  hasPlayback: boolean;
  onPause: () => void;
  onResume: () => void;
  onCancel: () => void;
  onPlaybackPlay: () => void;
  onPlaybackPause: () => void;
  onPlaybackStop: () => void;
  onPlaybackStep: (step: number) => void;
  disabled?: boolean;
}

const ACTION_LABELS: Partial<Record<BacktestRunStatus, string>> = {
  running: '暂停',
  paused: '恢复',
  pending: '取消',
  completed: '重新运行'
};

const PLAYBACK_STATUS_LABELS: Record<BacktestPlaybackStatus, string> = {
  idle: '实时',
  loading: '加载中',
  ready: '待播放',
  playing: '播放中',
  paused: '已暂停',
  ended: '已结束'
};

export function BacktestControls({
  status,
  playbackStatus,
  hasPlayback,
  onPause,
  onResume,
  onCancel,
  onPlaybackPlay,
  onPlaybackPause,
  onPlaybackStop,
  onPlaybackStep,
  disabled
}: BacktestControlsProps) {
  const normalizedStatus = status ?? 'pending';
  const canPause = normalizedStatus === 'running';
  const canResume = normalizedStatus === 'paused';
  const canCancel = normalizedStatus === 'running' || normalizedStatus === 'pending';
  const playbackDisabled = disabled || !hasPlayback;
  const playbackLabel = PLAYBACK_STATUS_LABELS[playbackStatus] ?? playbackStatus;

  return (
    <div className={styles.controlPanel} data-testid="backtest-controls">
      <div className={styles.controlSection}>
        <h3>执行控制</h3>
        <p>
          当前状态：<strong>{status ?? '未知'}</strong>
        </p>
        <div className={styles.controlButtons}>
          <button type="button" onClick={onPause} disabled={disabled || !canPause}>
            暂停
          </button>
          <button type="button" onClick={onResume} disabled={disabled || !canResume}>
            恢复
          </button>
          <button type="button" onClick={onCancel} disabled={disabled || !canCancel}>
            中断回测
          </button>
        </div>
        <p className={styles.controlHint}>{ACTION_LABELS[normalizedStatus] ?? '管理回测状态'}</p>
      </div>
      <div className={styles.controlSection}>
        <h3>回放控制</h3>
        <p>
          当前回放：<strong>{hasPlayback ? playbackLabel : '暂无历史数据'}</strong>
        </p>
        <div className={styles.controlButtons}>
          <button
            type="button"
            onClick={() => onPlaybackStep(-5)}
            disabled={playbackDisabled}
            title="快退 5 步"
          >
            «
          </button>
          <button
            type="button"
            onClick={() => onPlaybackStep(-1)}
            disabled={playbackDisabled}
            title="后退"
          >
            ‹
          </button>
          <button
            type="button"
            onClick={onPlaybackPlay}
            disabled={playbackDisabled}
            title="播放"
          >
            ▶
          </button>
          <button
            type="button"
            onClick={onPlaybackPause}
            disabled={playbackDisabled}
            title="暂停"
          >
            ⏸
          </button>
          <button
            type="button"
            onClick={() => onPlaybackStep(1)}
            disabled={playbackDisabled}
            title="前进"
          >
            ›
          </button>
          <button
            type="button"
            onClick={() => onPlaybackStep(5)}
            disabled={playbackDisabled}
            title="快进 5 步"
          >
            »
          </button>
          <button
            type="button"
            onClick={onPlaybackStop}
            disabled={disabled}
            title="返回实时"
          >
            实时
          </button>
        </div>
        {!hasPlayback ? (
          <p className={styles.controlHint}>尚未加载历史回放数据。</p>
        ) : null}
      </div>
    </div>
  );
}

export default BacktestControls;