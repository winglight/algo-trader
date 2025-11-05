import { useMemo, useState } from 'react';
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

function formatCurrencyTitle(value: number, currency: string | null | undefined) {
  const symbol = currency && currency.trim() ? currency.trim().toUpperCase() : 'USD';
  return value.toLocaleString('en-US', {
    style: 'currency',
    currency: symbol,
    minimumFractionDigits: 2,
    maximumFractionDigits: 6
  });
}

function AccountSummaryCard({ account, onRefresh, onViewDetails, onViewAnalytics }: AccountSummaryCardProps) {
  const [showAccountId, setShowAccountId] = useState(false);

  const maskedAccountId = useMemo(() => {
    const id = account.accountId ?? '';
    const visible = 2;
    if (id.length <= visible) return id;
    return `${id.slice(0, visible)}${'*'.repeat(id.length - visible)}`;
  }, [account.accountId]);

  const actions: PanelAction[] = [
    onViewAnalytics ? { label: 'Analytics', onClick: onViewAnalytics } : null,
    onRefresh ? { label: '刷新', onClick: onRefresh } : null,
    onViewDetails ? { label: '资金明细', onClick: onViewDetails } : null
  ].filter(Boolean) as PanelAction[];

  const metricItems: Array<{
    key: string;
    label: string;
    value: string;
    title?: string;
    variant?: 'default' | 'strong' | 'pnl' | 'accent';
    positive?: boolean;
  }> = [
    {
      key: 'equity',
      label: '账户净值',
      value: formatCurrency(account.equity, account.currency),
      title: formatCurrencyTitle(account.equity, account.currency),
      variant: 'strong'
    },
    {
      key: 'balance',
      label: '账户余额',
      value: formatCurrency(account.balance, account.currency),
      title: formatCurrencyTitle(account.balance, account.currency)
    },
    {
      key: 'available',
      label: '可用资金',
      value: formatCurrency(account.available, account.currency),
      title: formatCurrencyTitle(account.available, account.currency)
    },
    {
      key: 'marginUsed',
      label: '占用保证金',
      value: formatCurrency(account.marginUsed, account.currency),
      title: formatCurrencyTitle(account.marginUsed, account.currency)
    },
    {
      key: 'pnlRealized',
      label: 'Realized PnL',
      value: formatCurrency(account.pnlRealized, account.currency),
      title: formatCurrencyTitle(account.pnlRealized, account.currency),
      variant: 'pnl',
      positive: account.pnlRealized >= 0
    },
    {
      key: 'pnlUnrealized',
      label: 'Unrealized PnL',
      value: formatCurrency(account.pnlUnrealized, account.currency),
      title: formatCurrencyTitle(account.pnlUnrealized, account.currency),
      variant: 'pnl',
      positive: account.pnlUnrealized >= 0
    }
  ];

  const metricRows = [] as Array<typeof metricItems>;
  for (let i = 0; i < metricItems.length; i += 2) {
    metricRows.push(metricItems.slice(i, i + 2));
  }

  return (
    <PanelCard title="账户概览" actions={actions} className={styles.card}>
      <div className={styles.metaRow}>
        <div className={styles.accountGroup}>
          <div className={styles.accountId}>账户：{showAccountId ? account.accountId : maskedAccountId}</div>
          <button
            type="button"
            className={styles.visibilityToggle}
            onClick={() => setShowAccountId((v) => !v)}
            aria-pressed={showAccountId}
            aria-label={showAccountId ? '隐藏帐号' : '显示帐号'}
            title={showAccountId ? '隐藏帐号' : '显示帐号'}
          >
            {/* eye / eye-off icon */}
            {showAccountId ? (
              <svg viewBox="0 0 24 24" className={styles.eyeIcon} aria-hidden="true">
                <path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12z" fill="none" stroke="currentColor" strokeWidth="1.5"/>
                <path d="M12 9a3 3 0 1 1 0 6 3 3 0 0 1 0-6z" fill="none" stroke="currentColor" strokeWidth="1.5"/>
              </svg>
            ) : (
              <svg viewBox="0 0 24 24" className={styles.eyeIcon} aria-hidden="true">
                <path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12z" fill="none" stroke="currentColor" strokeWidth="1.5"/>
                <path d="M3 3l18 18" fill="none" stroke="currentColor" strokeWidth="1.5"/>
              </svg>
            )}
          </button>
        </div>
        {account.currency ? <div className={styles.currency}>币种：{account.currency}</div> : null}
      </div>
      <table className={styles.metricsTable}>
        <tbody>
          {metricRows.map((row, rowIndex) => (
            <tr key={rowIndex}>
              {row.map((item) => (
                <td key={item.key}>
                  <div className={styles.metricCell}>
                    <span className={styles.label}>{item.label}</span>
                    <span
                      className={clsx({
                        [styles.metricValue]: !item.variant || item.variant === 'default',
                        [styles.metricValueStrong]: item.variant === 'strong',
                        [styles.metricValuePnl]: item.variant === 'pnl',
                        [styles.metricValueAccent]: item.variant === 'accent'
                      })}
                      data-positive={item.variant === 'pnl' ? item.positive !== false : undefined}
                      title={item.title}
                    >
                      {item.value}
                    </span>
                  </div>
                </td>
              ))}
              {row.length < 2
                ? Array.from({ length: 2 - row.length }).map((_, index) => <td key={`empty-${index}`} />)
                : null}
            </tr>
          ))}
        </tbody>
      </table>
      <div className={styles.timestamp}>最近更新时间：{new Date(account.updatedAt).toLocaleString()}</div>
    </PanelCard>
  );
}

export default AccountSummaryCard;
