import PanelCard, { PanelAction } from './PanelCard';
import { useTranslation } from '@i18n';
import { useMemo, useState } from 'react';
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
  const [selectedSymbol, setSelectedSymbol] = useState<string>('__ALL__');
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

  const symbols = useMemo(() => {
    const uniq = Array.from(new Set(orders.map((o) => o.symbol)));
    return uniq.sort((a, b) => a.localeCompare(b));
  }, [orders]);

  const visibleOrders = useMemo(() => {
    return selectedSymbol === '__ALL__'
      ? orders
      : orders.filter((o) => o.symbol === selectedSymbol);
  }, [orders, selectedSymbol]);

  const handleSelectTag = (symbol: string | '__ALL__') => {
    setSelectedSymbol(symbol);
    if (symbol !== '__ALL__') {
      onSelectSymbol(symbol);
    }
  };

  return (
    <PanelCard
      title={t('dashboard.orders.title')}
      actions={actions}
      className={styles.card}
      headerMeta={
        <div className={styles.headerControls}>
          <span className={styles.lastSync}>{t('dashboard.orders.last_sync_prefix')}{formattedUpdated}</span>
          <div className={styles.assetTags}>
            <button
              type="button"
              className={`${styles.tag} ${selectedSymbol === '__ALL__' ? styles.tagSelected : ''}`}
              onClick={() => handleSelectTag('__ALL__')}
            >
              {t('dashboard.orders.filter_all')}
            </button>
            {symbols.map((sym) => (
              <button
                key={sym}
                type="button"
                className={`${styles.tag} ${selectedSymbol === sym ? styles.tagSelected : ''}`}
                onClick={() => handleSelectTag(sym)}
              >
                {sym}
              </button>
            ))}
          </div>
        </div>
      }
    >
      {visibleOrders.length === 0 ? (
        <div className={styles.empty}>{t('dashboard.orders.empty')}</div>
      ) : (
        <div className={styles.scrollArea}>
          <div className={styles.grid}>
            {visibleOrders.map((order) => (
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
