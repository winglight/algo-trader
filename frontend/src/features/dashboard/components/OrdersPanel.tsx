import PanelCard from './PanelCard';
import styles from './OrdersPanel.module.css';
import { OrderItem } from '../types';

interface OrdersPanelProps {
  orders: OrderItem[];
}

function formatStatus(status: OrderItem['status']) {
  switch (status) {
    case 'working':
      return { label: '挂单', className: styles.statusWorking };
    case 'filled':
      return { label: '已成交', className: styles.statusFilled };
    case 'cancelled':
      return { label: '已撤销', className: styles.statusCancelled };
    case 'rejected':
      return { label: '拒单', className: styles.statusRejected };
    case 'pending':
    default:
      return { label: '待触发', className: styles.statusPending };
  }
}

function OrdersPanel({ orders }: OrdersPanelProps) {
  return (
    <PanelCard
      title="订单跟踪"
      subtitle="挂单/成交状态一览"
      actions={[{ label: '批量撤单' }, { label: '下单' }]}
    >
      <div className={styles.tableWrapper}>
        <table className={styles.table}>
          <thead>
            <tr>
              <th>订单号</th>
              <th>合约</th>
              <th>方向</th>
              <th>类型</th>
              <th>数量</th>
              <th>成交</th>
              <th>价格</th>
              <th>状态</th>
              <th>来源</th>
              <th>更新时间</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            {orders.map((order) => {
              const statusInfo = formatStatus(order.status);
              return (
                <tr key={order.id}>
                  <td>{order.id}</td>
                  <td>{order.symbol}</td>
                  <td>{order.side === 'buy' ? '买入' : '卖出'}</td>
                  <td>{order.type.toUpperCase()}</td>
                  <td>{order.quantity}</td>
                  <td>{order.filled}</td>
                  <td>{order.price ? order.price.toFixed(2) : '-'}</td>
                  <td>
                    <span className={`${styles.status} ${statusInfo.className}`}>
                      {statusInfo.label}
                    </span>
                  </td>
                  <td>{order.source}</td>
                  <td>{new Date(order.updatedAt).toLocaleTimeString()}</td>
                  <td>
                    <div className={styles.actions}>
                      <button type="button" className={styles.actionButton}>
                        详情
                      </button>
                      <button type="button" className={styles.actionButton}>
                        撤单
                      </button>
                    </div>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </PanelCard>
  );
}

export default OrdersPanel;
