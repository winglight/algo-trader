import clsx from 'clsx';
import Modal from './Modal';
import styles from './OrderDetailModal.module.css';
import type { OrderItem } from '@features/dashboard/types';
import { resolveOrderSourceLabel, resolveOrderStrategyLabel } from '../../utils/orderLabels';

interface OrderDetailModalProps {
  open: boolean;
  order: OrderItem | null;
  onClose: () => void;
}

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

const formatDetailLabel = (key: string): string => {
  return key
    .split('_')
    .map((part) => part.charAt(0).toUpperCase() + part.slice(1))
    .join(' ');
};

const isTimestampKey = (key: string): boolean => /(time|date|timestamp)/i.test(key);

const formatDetailValue = (key: string, value: unknown): string => {
  if (value === null || value === undefined) {
    return '—';
  }
  if (typeof value === 'number') {
    return Number.isFinite(value) ? value.toString() : '—';
  }
  if (typeof value === 'boolean') {
    return value ? '是' : '否';
  }
  if (typeof value === 'string') {
    if (isTimestampKey(key)) {
      return formatTimestamp(value);
    }
    return value || '—';
  }
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
};

function OrderDetailModal({ open, order, onClose }: OrderDetailModalProps) {
  const remaining =
    order && order.remaining !== undefined
      ? order.remaining
      : order
      ? Math.max(order.quantity - order.filled, 0)
      : 0;
  const sourceLabel = order ? resolveOrderSourceLabel(order) : '—';
  const strategyLabel = order ? resolveOrderStrategyLabel(order) : '—';

  const summaryCards = order
    ? [
        { label: '合约', value: order.symbol ?? '—' },
        {
          label: '方向 / 类型',
          value: `${order.side === 'buy' ? '买入' : '卖出'} · ${
            order.type === 'market' ? '市价' : order.type.toUpperCase()
          }`
        },
        { label: '数量 / 成交 / 剩余', value: `${order.quantity} / ${order.filled} / ${remaining}` },
        {
          label: '委托价',
          value:
            order.limitPrice !== null && order.limitPrice !== undefined
              ? formatNumber(order.limitPrice, 4)
              : order.price !== undefined
              ? formatNumber(order.price, 4)
              : '市价',
          muted: order.limitPrice == null && order.price == null
        },
        {
          label: '成交价',
          value: formatNumber(order.fillPrice, 4),
          muted: order.fillPrice == null
        },
        { label: '状态', value: order.status },
        {
          label: 'PnL',
          value: formatSignedNumber(order.pnl),
          valueClass:
            order.pnl === null || order.pnl === undefined
              ? styles.valueMuted
              : order.pnl > 0
              ? styles.valuePositive
              : order.pnl < 0
              ? styles.valueNegative
              : styles.valueMuted
        },
        {
          label: '已实现 / 未实现',
          value: `${formatSignedNumber(order.realizedPnl)} / ${formatSignedNumber(order.unrealizedPnl)}`,
          muted: order.realizedPnl == null && order.unrealizedPnl == null
        },
        {
          label: '佣金',
          value: formatNumber(order.commission, 2),
          muted: order.commission == null
        },
        {
          label: '拒单原因',
          value: order.rejectionReason ?? '—',
          muted: !order.rejectionReason
        },
        { label: '来源', value: sourceLabel, muted: sourceLabel === '—' },
        {
          label: '策略 / 规则',
          value: strategyLabel,
          muted: strategyLabel === '—'
        },
        {
          label: '交易所 / 品种',
          value: `${order.exchange ?? '—'} / ${order.secType ?? '—'}`,
          muted: !(order.exchange || order.secType)
        },
        { label: '账户', value: order.account ?? '—', muted: !order.account },
        { label: '委托号', value: order.orderId ?? '—', muted: !order.orderId },
        { label: 'IB 订单号', value: order.ibOrderId ?? '—', muted: !order.ibOrderId },
        { label: '客户端订单号', value: order.clientOrderId ?? '—', muted: !order.clientOrderId },
        { label: '父订单号', value: order.parentOrderId ?? '—', muted: !order.parentOrderId },
        { label: '创建时间', value: formatTimestamp(order.createdAt), muted: !order.createdAt },
        { label: '执行时间', value: formatTimestamp(order.executedAt), muted: !order.executedAt },
        { label: '更新时间', value: formatTimestamp(order.updatedAt), muted: !order.updatedAt }
      ]
    : [];

  const rawEntries =
    order && order.raw
      ? Object.entries(order.raw).sort(([a], [b]) => a.localeCompare(b))
      : [];

  return (
    <Modal
      open={open}
      onClose={onClose}
      title={order ? `订单详情 · ${order.id}` : '订单详情'}
      subtitle="查看委托的完整参数、成交进度与来源"
      size="md"
    >
      {order ? (
        <div className={styles.container}>
          <div className={styles.summaryGrid}>
            {summaryCards.map(({ label, value, muted, valueClass }) => (
              <div key={label} className={styles.summaryCard}>
                <span className={styles.label}>{label}</span>
                <span
                  className={clsx(
                    styles.value,
                    muted && styles.valueMuted,
                    valueClass && valueClass
                  )}
                >
                  {value}
                </span>
              </div>
            ))}
          </div>

          {rawEntries.length ? (
            <>
              <h4 className={styles.sectionTitle}>数据库字段</h4>
              <dl className={styles.detailList}>
                {rawEntries.map(([key, value]) => (
                  <div key={key} className={styles.detailItem}>
                    <dt className={styles.detailKey}>{formatDetailLabel(key)}</dt>
                    <dd className={styles.detailValue}>{formatDetailValue(key, value)}</dd>
                  </div>
                ))}
              </dl>
            </>
          ) : null}
        </div>
      ) : null}
    </Modal>
  );
}

export default OrderDetailModal;
