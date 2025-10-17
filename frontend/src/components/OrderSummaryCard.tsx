import clsx from 'clsx';
import type { OrderItem } from '@features/dashboard/types';
import { resolveOrderSourceLabel, resolveOrderStrategyLabel } from '../utils/orderLabels';
import styles from './OrderSummaryCard.module.css';

interface OrderSummaryCardProps {
  order: OrderItem;
  onSelectSymbol?: (symbol: string) => void;
  onViewDetail?: (order: OrderItem) => void;
  onCancel?: (order: OrderItem) => void;
  cancelling?: boolean;
}

const statusInfo: Record<OrderItem['status'], { label: string; className: keyof typeof styles }> = {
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
  const magnitude = Math.abs(value).toFixed(2);
  if (value > 0) {
    return `+${magnitude}`;
  }
  if (value < 0) {
    return `-${magnitude}`;
  }
  return '0.00';
};

const formatShortDateTime = (value: string | null | undefined): string => {
  if (!value) {
    return '—';
  }
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) {
    return value;
  }
  return parsed.toLocaleString(undefined, {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit'
  });
};

const buildLineItems = (
  items: Array<{ key: string; text: string; className?: string } | null | undefined>
) =>
  items.filter((item): item is { key: string; text: string; className?: string } => Boolean(item));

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

  const pnlValue = order.pnl ?? null;
  const pnlClass =
    pnlValue === null
      ? styles.textMuted
      : pnlValue > 0
      ? styles.textPositive
      : pnlValue < 0
      ? styles.textNegative
      : styles.textMuted;

  const symbolLabel = order.symbol || '—';
  const sideText = order.side === 'buy' ? '买入' : '卖出';
  const typeLabel = order.type === 'market' ? '市价' : order.type.toUpperCase();
  const entryPrice =
    order.type === 'market'
      ? order.fillPrice ?? null
      : order.limitPrice ?? order.price ?? order.stopPrice ?? null;

  const typeSummary =
    entryPrice === null || entryPrice === undefined
      ? typeLabel
      : `${typeLabel}@${formatNumber(entryPrice, 2)}`;
  const sourceLabel = resolveOrderSourceLabel(order);
  const strategyLabel = resolveOrderStrategyLabel(order);

  const lineOne = buildLineItems([
    { key: 'side', text: `${sideText} ${order.quantity} ${symbolLabel}` },
    { key: 'type', text: typeSummary },
    { key: 'fill', text: `成交 ${order.filled}/${remaining}` },
    { key: 'status-text', text: `状态 ${status.label}` }
  ]);

  const lineTwo = buildLineItems([
    { key: 'pnl', text: `PnL ${formatSignedNumber(order.pnl)}`, className: pnlClass },
    { key: 'commission', text: `手续费 ${formatNumber(order.commission, 2)}` },
    { key: 'created', text: `创建 ${formatShortDateTime(order.createdAt)}` },
    { key: 'updated', text: `更新 ${formatShortDateTime(order.updatedAt)}` }
  ]);

  const lineThree = buildLineItems([
    { key: 'source', text: `来源 ${sourceLabel}` },
    { key: 'strategy', text: `策略 ${strategyLabel}` },
    { key: 'account', text: `账户 ${order.account ?? '—'}` },
    { key: 'ib', text: `IB ${order.ibOrderId ?? '—'}` },
    { key: 'orderId', text: `委托 ${order.orderId ?? '—'}` }
  ]);

  return (
    <div className={styles.card}>
      <div className={styles.topRow}>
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
        <div className={styles.actionGroup}>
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

      {lineOne.length ? (
        <div className={styles.line}>
          {lineOne.map(({ key, text, className }, index) => (
            <span key={key} className={clsx(styles.item, index === 0 && styles.itemPrimary, className)}>
              {text}
            </span>
          ))}
        </div>
      ) : null}

      {lineTwo.length ? (
        <div className={styles.line}>
          {lineTwo.map(({ key, text, className }, index) => (
            <span key={key} className={clsx(styles.item, index === 0 && styles.itemPrimary, className)}>
              {text}
            </span>
          ))}
        </div>
      ) : null}

      {lineThree.length ? (
        <div className={styles.line}>
          {lineThree.map(({ key, text, className }, index) => (
            <span key={key} className={clsx(styles.item, index === 0 && styles.itemPrimary, className)}>
              {text}
            </span>
          ))}
        </div>
      ) : null}
    </div>
  );
}

export default OrderSummaryCard;
