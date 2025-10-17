import clsx from 'clsx';
import type { OrderItem } from '@features/dashboard/types';
import styles from './OrderSummaryCard.module.css';

interface OrderSummaryCardProps {
  order: OrderItem;
  onSelectSymbol?: (symbol: string) => void;
  onViewDetail?: (order: OrderItem) => void;
  onCancel?: (order: OrderItem) => void;
  cancelling?: boolean;
}

const statusInfo: Record<
  OrderItem['status'],
  { label: string; className: keyof typeof styles }
> = {
  working: { label: '挂单', className: 'statusWorking' },
  pending: { label: '待触发', className: 'statusPending' },
  filled: { label: '已成交', className: 'statusFilled' },
  cancelled: { label: '已撤销', className: 'statusCancelled' },
  rejected: { label: '拒单', className: 'statusRejected' }
};

const isCancellable = (order: OrderItem): boolean =>
  order.status === 'working' || order.status === 'pending';

const formatNumber = (value: number | null | undefined, fractionDigits = 2): string => {
  if (value === null || value === undefined || !Number.isFinite(value)) {
    return '—';
  }
  return value.toFixed(fractionDigits);
};

const formatSignedNumber = (value: number | null | undefined): string => {
  if (value === null || value === undefined || !Number.isFinite(value)) {
    return '—';
  }
  const formatted = Math.abs(value).toFixed(2);
  if (value > 0) {
    return `+${formatted}`;
  }
  if (value < 0) {
    return `-${formatted}`;
  }
  return '0.00';
};

const formatTimestamp = (value: string | null | undefined): string => {
  if (!value) {
    return '—';
  }
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) {
    return value;
  }
  return `${parsed.toLocaleDateString()} ${parsed.toLocaleTimeString([], {
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit'
  })}`;
};

function OrderSummaryCard({
  order,
  onSelectSymbol,
  onViewDetail,
  onCancel,
  cancelling
}: OrderSummaryCardProps) {
  const status = statusInfo[order.status];
  const remaining = order.remaining ?? Math.max(order.quantity - order.filled, 0);
  const cancellable = onCancel ? isCancellable(order) : false;

  const strategyLabel =
    order.strategyName ?? order.strategy ?? order.ruleId ?? order.orderSource ?? '—';

  const pnlValue = order.pnl ?? null;
  const pnlClass =
    pnlValue === null
      ? styles.valueMuted
      : pnlValue > 0
      ? styles.valuePositive
      : pnlValue < 0
      ? styles.valueNegative
      : styles.valueMuted;

  const symbolLabel = order.symbol || '—';

  return (
    <div className={styles.card}>
      <div className={styles.header}>
        <div className={styles.symbolGroup}>
          <button
            type="button"
            className={styles.symbolButton}
            onClick={() => onSelectSymbol?.(symbolLabel)}
          >
            {symbolLabel}
          </button>
          <span className={clsx(styles.statusChip, styles[status.className])}>{status.label}</span>
        </div>
        <div className={styles.headerActions}>
          {onViewDetail ? (
            <button
              type="button"
              className={styles.actionButton}
              onClick={() => onViewDetail(order)}
            >
              详情
            </button>
          ) : null}
          {onCancel ? (
            <button
              type="button"
              className={styles.actionButton}
              onClick={() => onCancel(order)}
              disabled={!cancellable || Boolean(cancelling)}
            >
              {cancelling ? '撤单中…' : '撤单'}
            </button>
          ) : null}
        </div>
      </div>

      <div className={styles.metaRow}>
        <span>
          {order.side === 'buy' ? '买入' : '卖出'} ·{' '}
          {order.type === 'market' ? '市价' : order.type.toUpperCase()}
        </span>
        <span>ID {order.id}</span>
      </div>
      <div className={styles.metaRow}>
        <span>委托号：{order.orderId ?? '—'}</span>
        <span>IB：{order.ibOrderId ?? '—'}</span>
      </div>

      <div className={styles.metrics}>
        <div className={styles.metric}>
          <span className={styles.label}>委托数量</span>
          <span className={styles.value}>{order.quantity}</span>
        </div>
        <div className={styles.metric}>
          <span className={styles.label}>成交 / 剩余</span>
          <span className={styles.value}>
            {order.filled} / {remaining}
          </span>
        </div>
        <div className={styles.metric}>
          <span className={styles.label}>委托价</span>
          <span className={clsx(styles.value, !order.limitPrice && !order.price && styles.valueMuted)}>
            {order.limitPrice !== null && order.limitPrice !== undefined
              ? formatNumber(order.limitPrice, 2)
              : order.price !== undefined
              ? formatNumber(order.price, 2)
              : '市价'}
          </span>
        </div>
        <div className={styles.metric}>
          <span className={styles.label}>成交价</span>
          <span className={clsx(styles.value, order.fillPrice == null && styles.valueMuted)}>
            {formatNumber(order.fillPrice, 2)}
          </span>
        </div>
        <div className={styles.metric}>
          <span className={styles.label}>手续费</span>
          <span className={clsx(styles.value, order.commission == null && styles.valueMuted)}>
            {formatNumber(order.commission, 2)}
          </span>
        </div>
        <div className={styles.metric}>
          <span className={styles.label}>盈亏</span>
          <span className={clsx(styles.value, pnlClass)}>{formatSignedNumber(pnlValue)}</span>
        </div>
      </div>

      <div className={styles.context}>
        <div className={styles.contextItem}>
          <span className={styles.label}>来源</span>
          <span className={styles.value}>{order.source}</span>
        </div>
        <div className={styles.contextItem}>
          <span className={styles.label}>策略 / 规则</span>
          <span className={clsx(styles.value, !strategyLabel || strategyLabel === '—' ? styles.valueMuted : undefined)}>
            {strategyLabel}
          </span>
        </div>
        <div className={styles.contextItem}>
          <span className={styles.label}>交易所 / 品种</span>
          <span className={clsx(styles.value, styles.valueMuted)}>
            {(order.exchange ?? '—') + ' / ' + (order.secType ?? '—')}
          </span>
        </div>
        <div className={styles.contextItem}>
          <span className={styles.label}>账户</span>
          <span className={clsx(styles.value, !order.account ? styles.valueMuted : undefined)}>
            {order.account ?? '—'}
          </span>
        </div>
      </div>

      <div className={styles.footer}>
        <span>创建 {formatTimestamp(order.createdAt)}</span>
        <span>更新时间 {formatTimestamp(order.updatedAt)}</span>
        <span>执行 {formatTimestamp(order.executedAt)}</span>
      </div>
    </div>
  );
}

export default OrderSummaryCard;
