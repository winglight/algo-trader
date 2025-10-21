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
  rejected: { label: '拒单', className: 'statusRejected' },
  inactive: { label: '已失效', className: 'statusInactive' }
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
  const status = statusInfo[order.status] ?? statusInfo.working;
  const cancellable = onCancel ? isCancellable(order) : false;

  const cardClass = clsx(
    styles.card,
    order.side === 'buy' ? styles.cardBuy : styles.cardSell,
    {
      [styles.cardFilled]: order.status === 'filled',
      [styles.cardCancelled]: order.status === 'cancelled',
      [styles.cardRejected]: order.status === 'rejected',
      [styles.cardPending]: order.status === 'pending',
      [styles.cardWorking]: order.status === 'working',
      [styles.cardInactive]: order.status === 'inactive'
    }
  );

  const pnlValue = order.pnl ?? null;
  const pnlClass =
    pnlValue === null
      ? styles.textMuted
      : pnlValue > 0
      ? styles.textPositive
      : pnlValue < 0
      ? styles.textNegative
      : styles.textMuted;

  const quantityValue = Math.abs(order.quantity ?? 0);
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
    { key: 'summary', text: `${sideText} ${quantityValue} ${symbolLabel}` },
    { key: 'type', text: typeSummary }
  ]);

  const lineTwo = buildLineItems([
    { key: 'pnl', text: `PnL ${formatSignedNumber(order.pnl)}`, className: pnlClass },
    { key: 'commission', text: `手续费 ${formatNumber(order.commission, 2)}` }
  ]);

  const lineThree = buildLineItems([
    { key: 'source', text: `来源 ${sourceLabel}` },
    { key: 'strategy', text: `策略 ${strategyLabel}` }
  ]);

  const lineMeta = buildLineItems([
    { key: 'updated', text: `最新更新 ${formatShortDateTime(order.updatedAt)}` }
  ]);

  const handleCardClick = () => {
    if (onViewDetail) {
      onViewDetail(order);
    }
  };

  return (
    <div
      className={clsx(cardClass, onViewDetail && styles.cardInteractive)}
      role={onViewDetail ? 'button' : undefined}
      tabIndex={onViewDetail ? 0 : undefined}
      onClick={handleCardClick}
      onKeyDown={(event) => {
        if (!onViewDetail) {
          return;
        }
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault();
          onViewDetail(order);
        }
      }}
    >
      <div className={styles.topRow}>
        <div className={styles.symbolGroup}>
          <button
            type="button"
            className={styles.symbolButton}
            onClick={(event) => {
              event.stopPropagation();
              onSelectSymbol?.(symbolLabel);
            }}
          >
            {symbolLabel}
          </button>
          <span className={clsx(styles.statusChip, styles[status.className])}>{status.label}</span>
        </div>
        <div className={styles.actionGroup}>
          {onCancel ? (
            <button
              type="button"
              className={styles.actionButton}
              onClick={(event) => {
                event.stopPropagation();
                onCancel(order);
              }}
              disabled={!cancellable || Boolean(cancelling)}
            >
              {cancelling ? '撤单中…' : '撤单'}
            </button>
          ) : null}
        </div>
      </div>

      {lineOne.length ? (
        <div className={styles.line}>
          {lineOne.map(({ key, text, className }) => (
            <span key={key} className={clsx(styles.item, className)}>
              {text}
            </span>
          ))}
        </div>
      ) : null}

      {lineTwo.length ? (
        <div className={styles.line}>
          {lineTwo.map(({ key, text, className }) => (
            <span key={key} className={clsx(styles.item, className)}>
              {text}
            </span>
          ))}
        </div>
      ) : null}

      {lineThree.length ? (
        <div className={styles.line}>
          {lineThree.map(({ key, text, className }) => (
            <span key={key} className={clsx(styles.item, className)}>
              {text}
            </span>
          ))}
        </div>
      ) : null}

      {lineMeta.length ? (
        <div className={styles.line}>
          {lineMeta.map(({ key, text, className }) => (
            <span key={key} className={clsx(styles.item, styles.metaItem, className)}>
              {text}
            </span>
          ))}
        </div>
      ) : null}
    </div>
  );
}

export default OrderSummaryCard;
