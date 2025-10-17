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
  onCreateOrder: () => void;
}

function OrdersPanel({
  orders,
  onSelectSymbol,
  onViewDetail,
  onCancel,
  onRefresh,
  onCreateOrder
}: OrdersPanelProps) {
  const actions: PanelAction[] = [
    { label: '下单', onClick: onCreateOrder, variant: 'primary' },
    onRefresh ? { label: '刷新', onClick: onRefresh } : null
  ].filter(Boolean) as PanelAction[];

  return (
    <PanelCard title="订单列表" actions={actions} className={styles.card}>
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
