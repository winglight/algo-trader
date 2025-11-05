import clsx from 'clsx';
import type { OrderItem } from '@features/dashboard/types';
import { formatLocalDateTime } from '../utils/dateTime';
import { useTranslation } from '@i18n';
import { resolveOrderOriginLabel } from '../utils/orderLabels';
import styles from './OrderSummaryCard.module.css';

interface OrderSummaryCardProps {
  order: OrderItem;
  onSelectSymbol?: (symbol: string) => void;
  onViewDetail?: (order: OrderItem) => void;
  onCancel?: (order: OrderItem) => void;
  cancelling?: boolean;
}

const statusClassMap: Record<OrderItem['status'], keyof typeof styles> = {
  working: 'statusWorking',
  pending: 'statusPending',
  filled: 'statusFilled',
  cancelled: 'statusCancelled',
  rejected: 'statusRejected',
  inactive: 'statusInactive'
};

const isCancellable = (order: OrderItem): boolean =>
  order.status === 'working' || order.status === 'pending';

const formatNumber = (value: number | null | undefined, fractionDigits = 2): string => {
  if (value === null || value === undefined || !Number.isFinite(value)) {
    return '—';
  }
  return value.toFixed(fractionDigits);
};

const formatSignedNumber = (value: number | null | undefined, fractionDigits = 2): string => {
  if (value === null || value === undefined || !Number.isFinite(value)) {
    return '—';
  }
  const sign = value > 0 ? '+' : '';
  return `${sign}${value.toFixed(fractionDigits)}`;
};

const formatShortDateTime = (value: string | null | undefined, locale?: string): string =>
  formatLocalDateTime(value, locale, true);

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
  const { t, i18n } = useTranslation();
  const statusClass = statusClassMap[order.status] ?? statusClassMap.working;
  const statusLabel = t(`dashboard.orders.card.status.${order.status}`);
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

  const quantityValue = Math.abs(order.quantity ?? 0);
  const symbolLabel = order.symbol || '—';
  const sideText = order.side === 'buy' ? t('dashboard.orders.card.side.buy') : t('dashboard.orders.card.side.sell');
  const typeLabel = order.type === 'market' ? t('dashboard.orders.card.order_type.market') : order.type.toUpperCase();
  const entryPrice =
    order.type === 'market'
      ? order.fillPrice ?? null
      : order.limitPrice ?? order.price ?? order.stopPrice ?? null;

  const typeSummary =
    entryPrice === null || entryPrice === undefined
      ? typeLabel
      : `${typeLabel}@${formatNumber(entryPrice, 2)}`;
  const lineOne = buildLineItems([
    { key: 'summary', text: `${sideText} ${quantityValue} ${symbolLabel}` },
    { key: 'type', text: typeSummary }
  ]);

  // PnL & Commission row
  const pnlText = `${t('dashboard.orders.card.pnl_prefix')}${formatSignedNumber(order.pnl)}`;
  const pnlClassName =
    order.pnl === null || order.pnl === undefined || !Number.isFinite(order.pnl as number)
      ? styles.textMuted
      : order.pnl > 0
      ? styles.textPositive
      : order.pnl < 0
      ? styles.textNegative
      : styles.textMuted;

  const commissionText = `${t('dashboard.orders.card.commission_prefix')}${formatNumber(order.commission, 2)}`;

  const lineStats = buildLineItems([
    { key: 'pnl', text: pnlText, className: pnlClassName },
    { key: 'commission', text: commissionText }
  ]);

  const originLabel = resolveOrderOriginLabel(order);
  const lineMeta = buildLineItems([
    originLabel ? { key: 'origin', text: `${t('dashboard.orders.card.origin_prefix')}${originLabel}` } : null,
    { key: 'updated', text: `${t('dashboard.orders.card.meta.last_updated_prefix')}${formatShortDateTime(order.updatedAt, i18n.language)}` }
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
          <span className={clsx(styles.statusChip, styles[statusClass])}>{statusLabel}</span>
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
              {cancelling ? t('dashboard.orders.card.actions.cancelling') : t('dashboard.orders.card.actions.cancel')}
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


      {lineStats.length ? (
        <div className={styles.line}>
          {lineStats.map(({ key, text, className }) => (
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
