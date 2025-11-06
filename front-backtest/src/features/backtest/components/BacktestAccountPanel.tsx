import styles from './BacktestDashboard.module.css';
import type {
  BacktestAccountSnapshot,
  BacktestPlaybackMode,
  BacktestPlaybackStatus
} from '../types';

export interface BacktestAccountPanelProps {
  snapshot: BacktestAccountSnapshot | null;
  mode: BacktestPlaybackMode;
  playbackStatus: BacktestPlaybackStatus;
  activeTimestamp?: string | null;
  isLoading?: boolean;
}

const formatCurrency = (value: number | null | undefined): string => {
  if (typeof value !== 'number' || !Number.isFinite(value)) {
    return '—';
  }
  return new Intl.NumberFormat('zh-CN', { style: 'currency', currency: 'CNY' }).format(value);
};

const MODE_LABELS: Record<BacktestPlaybackMode, string> = {
  realtime: '实时追踪',
  playback: '历史回放'
};

const PLAYBACK_STATUS_LABELS: Record<BacktestPlaybackStatus, string> = {
  idle: '实时',
  loading: '加载中',
  ready: '待播放',
  playing: '播放中',
  paused: '已暂停',
  ended: '已结束'
};

const formatTimestamp = (value: string | null | undefined): string | null => {
  if (!value) {
    return null;
  }
  const parsed = Date.parse(value);
  if (!Number.isFinite(parsed)) {
    return null;
  }
  return new Date(parsed).toLocaleString('zh-CN');
};

export function BacktestAccountPanel({
  snapshot,
  mode,
  playbackStatus,
  activeTimestamp,
  isLoading = false
}: BacktestAccountPanelProps) {
  const modeLabel = MODE_LABELS[mode] ?? mode;
  const playbackLabel = PLAYBACK_STATUS_LABELS[playbackStatus] ?? playbackStatus;
  const referenceTimestamp = mode === 'playback' ? activeTimestamp ?? snapshot?.timestamp : snapshot?.timestamp;
  const formattedReference = formatTimestamp(referenceTimestamp);

  if (isLoading) {
    return (
      <div className={styles.accountPanel} data-testid="backtest-account-loading">
        <h3>账户概览</h3>
        <p className={styles.accountStatus}>数据加载中，请稍候…</p>
      </div>
    );
  }

  if (!snapshot) {
    return (
      <div className={styles.accountPanel} data-testid="backtest-account-empty">
        <h3>账户概览</h3>
        <p className={styles.accountStatus}>
          {mode === 'playback' ? '尚无历史账户快照。' : '当前未选择回测或尚无账户数据。'}
        </p>
      </div>
    );
  }

  return (
    <div className={styles.accountPanel} data-testid="backtest-account">
      <h3>账户概览</h3>
      <p className={styles.accountStatus}>
        模式：<strong>{modeLabel}</strong>
        {mode === 'playback' ? <span>（{playbackLabel}）</span> : null}
      </p>
      {formattedReference ? (
        <p className={styles.accountStatus}>
          参考时间：<strong>{formattedReference}</strong>
        </p>
      ) : null}
      <dl>
        <dt>账户余额</dt>
        <dd>{formatCurrency(snapshot.balance)}</dd>
        <dt>现金</dt>
        <dd>{formatCurrency(snapshot.cash)}</dd>
        <dt>未实现盈亏</dt>
        <dd>{formatCurrency(snapshot.unrealizedPnl)}</dd>
        <dt>已实现盈亏</dt>
        <dd>{formatCurrency(snapshot.realizedPnl)}</dd>
      </dl>
      {snapshot.positions?.length ? (
        <div>
          <h4>持仓</h4>
          <ul>
            {snapshot.positions.map((position) => (
              <li key={position.symbol}>
                <strong>{position.symbol}</strong> × {position.quantity}{' '}
                (均价 {formatCurrency(position.avgPrice ?? null)}，最新价{' '}
                {formatCurrency(position.marketPrice ?? null)})
              </li>
            ))}
          </ul>
        </div>
      ) : null}
    </div>
  );
}

export default BacktestAccountPanel;