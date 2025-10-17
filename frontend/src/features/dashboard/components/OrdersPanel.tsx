import PanelCard, { PanelAction } from './PanelCard';
import styles from './OrdersPanel.module.css';
import OrderSummaryCard from '@components/OrderSummaryCard';
import type { OrderItem } from '../types';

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
  const actions: PanelAction[] = [
    { label: '下单', onClick: onCreateOrder, variant: 'primary' },
    onSync
      ? {
          label: syncInProgress ? '同步中…' : '同步',
          onClick: syncInProgress ? undefined : onSync,
          disabled: Boolean(syncInProgress)
        }
      : null,
    onRefresh ? { label: '刷新', onClick: onRefresh } : null
  ].filter(Boolean) as PanelAction[];

  const formattedUpdated = (() => {
    if (!lastUpdated) {
      return '—';
    }
    const date = new Date(lastUpdated);
    if (Number.isNaN(date.getTime())) {
      return lastUpdated;
    }
    return date.toLocaleString(undefined, {
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit'
    });
  })();

  return (
    <PanelCard title="订单列表" actions={actions} className={styles.card}>
      <div className={styles.meta}>最新同步：{formattedUpdated}</div>
      {orders.length === 0 ? (
        <div className={styles.empty}>暂无委托记录</div>
      ) : (
        <div className={styles.scrollArea}>
          <div className={styles.cardList}>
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
