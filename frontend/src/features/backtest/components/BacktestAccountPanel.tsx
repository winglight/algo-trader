import styles from './BacktestDashboard.module.css';
import type { BacktestAccountSnapshot } from '../types';

export interface BacktestAccountPanelProps {
  snapshot: BacktestAccountSnapshot | null;
}

const formatCurrency = (value: number | null | undefined): string => {
  if (typeof value !== 'number' || !Number.isFinite(value)) {
    return '—';
  }
  return new Intl.NumberFormat('zh-CN', { style: 'currency', currency: 'CNY' }).format(value);
};

export function BacktestAccountPanel({ snapshot }: BacktestAccountPanelProps) {
  if (!snapshot) {
    return (
      <div className={styles.accountPanel} data-testid="backtest-account-empty">
        <h3>账户概览</h3>
        <p>当前未选择回测或尚无账户数据。</p>
      </div>
    );
  }

  return (
    <div className={styles.accountPanel} data-testid="backtest-account">
      <h3>账户概览</h3>
      <dl>
        <dt>更新时间</dt>
        <dd>{new Date(snapshot.timestamp).toLocaleString('zh-CN')}</dd>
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
