import PanelCard, { PanelAction } from './PanelCard';
import { useTranslation } from '@i18n';
import styles from './OrdersPanel.module.css';
import OrderSummaryCard from '@components/OrderSummaryCard';
import type { OrderItem } from '../types';
import { formatLocalDateTime } from '../../../utils/dateTime';

interface OrdersPanelProps {
  orders: OrderItem[];
  onSelectSymbol: (symbol: string) => void;
  onViewDetail: (order: OrderItem) => void;
  onCancel?: (order: OrderItem) => void;
  onRefresh?: () => void;
  onSync?: () => void;
  syncInProgress?: boolean;
  lastUpdated?: string;
  onCreateOrder: () => void;
}

function OrdersPanel({
  orders,
  onSelectSymbol,
  onViewDetail,
  onCancel,
  onRefresh,
  onSync,
  syncInProgress,
  lastUpdated,
  onCreateOrder
}: OrdersPanelProps) {
  const { t, i18n } = useTranslation();
  const actions: PanelAction[] = [
    { label: t('dashboard.orders.actions.place_order'), onClick: onCreateOrder, variant: 'primary' },
    onSync
      ? {
          label: syncInProgress ? t('dashboard.orders.actions.syncing') : t('dashboard.orders.actions.sync'),
          onClick: syncInProgress ? undefined : onSync,
          disabled: Boolean(syncInProgress)
        }
      : null,
    onRefresh ? { label: t('dashboard.orders.actions.refresh'), onClick: onRefresh } : null
  ].filter(Boolean) as PanelAction[];

  const formattedUpdated = lastUpdated
    ? formatLocalDateTime(lastUpdated, i18n.language)
    : '—';

  return (
    <PanelCard title={t('dashboard.orders.title')} actions={actions} className={styles.card}>
      <div className={styles.meta}>{t('dashboard.orders.last_sync_prefix')}{formattedUpdated}</div>
      {orders.length === 0 ? (
        <div className={styles.empty}>{t('dashboard.orders.empty')}</div>
      ) : (
        <div className={styles.scrollArea}>
          <div className={styles.grid}>
            {orders.map((order) => (
              <OrderSummaryCard
                key={order.id}
                order={order}
                onSelectSymbol={onSelectSymbol}
                onViewDetail={onViewDetail}
                onCancel={onCancel}
              />
            ))}
          </div>
        </div>
      )}
    </PanelCard>
  );
}

export default OrdersPanel;
