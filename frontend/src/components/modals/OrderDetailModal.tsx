import Modal from './Modal';
import styles from './OrderDetailModal.module.css';
import type { OrderItem } from '@features/dashboard/types';

interface OrderDetailModalProps {
  open: boolean;
  order: OrderItem | null;
  onClose: () => void;
}

const formatTimestamp = (value: string | undefined): string => {
  if (!value) {
    return '—';
  }
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) {
    return value;
  }
  return `${parsed.toLocaleDateString()} ${parsed.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })}`;
};

function OrderDetailModal({ open, order, onClose }: OrderDetailModalProps) {
  return (
    <Modal
      open={open}
      onClose={onClose}
      title={order ? `订单详情 · ${order.id}` : '订单详情'}
      subtitle="查看委托的完整参数、成交进度与来源"
      size="md"
    >
      {order ? (
        <div className={styles.grid}>
          <div className={styles.card}>
            <span className={styles.label}>合约</span>
            <span className={styles.value}>{order.symbol}</span>
          </div>
          <div className={styles.card}>
            <span className={styles.label}>方向 / 类型</span>
            <span className={styles.value}>
              {order.side === 'buy' ? '买入' : '卖出'} · {order.type.toUpperCase()}
            </span>
          </div>
          <div className={styles.card}>
            <span className={styles.label}>数量 / 成交</span>
            <span className={styles.value}>
              {order.quantity} / {order.filled}
            </span>
          </div>
          <div className={styles.card}>
            <span className={styles.label}>价格</span>
            <span className={styles.value}>{order.price ? order.price.toFixed(4) : '市价'}</span>
          </div>
          <div className={styles.card}>
            <span className={styles.label}>状态</span>
            <span className={styles.value}>{order.status}</span>
          </div>
          <div className={styles.card}>
            <span className={styles.label}>来源</span>
            <span className={styles.value}>{order.source}</span>
          </div>
          <div className={styles.card}>
            <span className={styles.label}>最近更新时间</span>
            <span className={styles.value}>{formatTimestamp(order.updatedAt)}</span>
          </div>
        </div>
      ) : null}
    </Modal>
  );
}

export default OrderDetailModal;
