import PanelCard from './PanelCard';
import styles from './AccountSummaryCard.module.css';
import { AccountSummary } from '../types';

interface AccountSummaryCardProps {
  account: AccountSummary;
}

function formatCurrency(value: number, currency: string | null | undefined) {
  const symbol = currency && currency.trim() ? currency.trim().toUpperCase() : 'USD';
  return value.toLocaleString('en-US', {
    style: 'currency',
    currency: symbol,
    maximumFractionDigits: 2
  });
}

function AccountSummaryCard({ account }: AccountSummaryCardProps) {
  return (
    <PanelCard
      title="账户概览"
      subtitle="实时账户资金与盈亏"
      actions={[{ label: '刷新' }, { label: '查看明细' }]}
      badges={[
        { label: `账户：${account.accountId}` },
        account.currency ? { label: `币种：${account.currency}` } : null
      ].filter(Boolean) as { label: string }[]}
    >
      <div className={styles.summaryGrid}>
        <div className={styles.metric}>
          <span className={styles.label}>账户净值</span>
          <span className={styles.value}>{formatCurrency(account.equity, account.currency)}</span>
        </div>
        <div className={styles.metric}>
          <span className={styles.label}>可用资金</span>
          <span className={styles.value}>{formatCurrency(account.available, account.currency)}</span>
        </div>
        <div className={styles.metric}>
          <span className={styles.label}>当日盈亏</span>
          <span
            className={`${styles.value} ${account.pnlDaily >= 0 ? styles.positive : styles.negative}`}
          >
            {formatCurrency(account.pnlDaily, account.currency)}
          </span>
        </div>
        <div className={styles.metric}>
          <span className={styles.label}>累计盈亏</span>
          <span
            className={`${styles.value} ${account.pnlTotal >= 0 ? styles.positive : styles.negative}`}
          >
            {formatCurrency(account.pnlTotal, account.currency)}
          </span>
        </div>
        <div className={styles.metric}>
          <span className={styles.label}>账户余额</span>
          <span className={styles.value}>{formatCurrency(account.balance, account.currency)}</span>
        </div>
        <div className={styles.metric}>
          <span className={styles.label}>占用保证金</span>
          <span className={styles.value}>{formatCurrency(account.marginUsed, account.currency)}</span>
        </div>
      </div>
      <div className={styles.timestamp}>最近更新时间：{new Date(account.updatedAt).toLocaleString()}</div>
    </PanelCard>
  );
}

export default AccountSummaryCard;
