import clsx from 'clsx';
import PanelCard, { PanelAction } from './PanelCard';
import styles from './AccountSummaryCard.module.css';
import { AccountSummary } from '../types';

interface AccountSummaryCardProps {
  account: AccountSummary;
  onRefresh?: () => void;
  onViewDetails?: () => void;
  onViewAnalytics?: () => void;
}

function formatCurrency(value: number, currency: string | null | undefined) {
  const symbol = currency && currency.trim() ? currency.trim().toUpperCase() : 'USD';
  return value.toLocaleString('en-US', {
    style: 'currency',
    currency: symbol,
    maximumFractionDigits: 2
  });
}

function formatPercent(value: number) {
  const percent = Number.isFinite(value) ? value * 100 : 0;
  return `${percent.toFixed(2)}%`;
}

function AccountSummaryCard({ account, onRefresh, onViewDetails, onViewAnalytics }: AccountSummaryCardProps) {
  const actions: PanelAction[] = [
    onViewAnalytics ? { label: 'Analytics', onClick: onViewAnalytics } : null,
    onRefresh ? { label: '刷新', onClick: onRefresh } : null,
    onViewDetails ? { label: '资金明细', onClick: onViewDetails } : null
  ].filter(Boolean) as PanelAction[];

  const metricItems: Array<{
    key: string;
    label: string;
    value: string;
    variant?: 'default' | 'strong' | 'pnl' | 'accent';
    positive?: boolean;
  }> = [
    {
      key: 'equity',
      label: '账户净值',
      value: formatCurrency(account.equity, account.currency),
      variant: 'strong'
    },
    {
      key: 'available',
      label: '可用资金',
      value: formatCurrency(account.available, account.currency)
    },
    {
      key: 'pnlDaily',
      label: '当日盈亏',
      value: formatCurrency(account.pnlDaily, account.currency),
      variant: 'pnl',
      positive: account.pnlDaily >= 0
    },
    {
      key: 'pnlTotal',
      label: '累计盈亏',
      value: formatCurrency(account.pnlTotal, account.currency),
      variant: 'pnl',
      positive: account.pnlTotal >= 0
    },
    {
      key: 'pnlRealized',
      label: '已实现盈亏',
      value: formatCurrency(account.pnlRealized, account.currency),
      variant: 'pnl',
      positive: account.pnlRealized >= 0
    },
    {
      key: 'pnlUnrealized',
      label: '未实现盈亏',
      value: formatCurrency(account.pnlUnrealized, account.currency),
      variant: 'pnl',
      positive: account.pnlUnrealized >= 0
    },
    {
      key: 'balance',
      label: '账户余额',
      value: formatCurrency(account.balance, account.currency)
    },
    {
      key: 'marginUsed',
      label: '占用保证金',
      value: formatCurrency(account.marginUsed, account.currency)
    },
    {
      key: 'marginRatio',
      label: '保证金占比',
      value: formatPercent(account.marginRatio),
      variant: 'accent'
    }
  ];

  return (
    <PanelCard title="账户概览" actions={actions} className={styles.card}>
      <div className={styles.metaRow}>
        <div className={styles.accountId}>账户：{account.accountId}</div>
        {account.currency ? <div className={styles.currency}>币种：{account.currency}</div> : null}
      </div>
      <div className={styles.metricsGrid}>
        {metricItems.map((item) => (
          <div key={item.key} className={styles.metricBlock}>
            <span className={styles.label}>{item.label}</span>
            <span
              className={clsx({
                [styles.metricValue]: !item.variant || item.variant === 'default',
                [styles.metricValueStrong]: item.variant === 'strong',
                [styles.metricValuePnl]: item.variant === 'pnl',
                [styles.metricValueAccent]: item.variant === 'accent'
              })}
              data-positive={item.variant === 'pnl' ? item.positive !== false : undefined}
            >
              {item.value}
            </span>
          </div>
        ))}
      </div>
      <div className={styles.timestamp}>最近更新时间：{new Date(account.updatedAt).toLocaleString()}</div>
    </PanelCard>
  );
}

export default AccountSummaryCard;
