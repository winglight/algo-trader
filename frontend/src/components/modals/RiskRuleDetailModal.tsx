import { useEffect, useState } from 'react';
import Modal from './Modal';
import styles from './RiskRuleDetailModal.module.css';
import type { OrderItem, RiskRuleItem } from '@features/dashboard/types';
import { useAppSelector } from '@store/hooks';
import { listOrders, OrdersApiError } from '@services/ordersApi';

interface RiskRuleDetailModalProps {
  open: boolean;
  rule: RiskRuleItem | null;
  onClose: () => void;
}

const formatNumber = (value?: number | null, digits = 2): string => {
  if (typeof value !== 'number' || Number.isNaN(value)) {
    return '—';
  }
  return value.toFixed(digits);
};

const formatSide = (side: OrderItem['side']): string => {
  return side === 'sell' ? '卖出' : '买入';
};

const STATUS_LABELS: Record<OrderItem['status'], string> = {
  working: '进行中',
  filled: '已成交',
  cancelled: '已撤销',
  rejected: '已拒绝',
  pending: '待提交'
};

const formatStatus = (status: OrderItem['status']): string => {
  return STATUS_LABELS[status] ?? status;
};

const formatQuantity = (value: number): string => {
  if (!Number.isFinite(value)) {
    return '—';
  }
  const digits = Math.abs(value) < 1 ? 2 : 0;
  return value.toLocaleString('en-US', {
    minimumFractionDigits: digits,
    maximumFractionDigits: Math.max(digits, 2)
  });
};

const formatDateTime = (value: string | undefined): string => {
  if (!value) {
    return '—';
  }
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return '—';
  }
  return date.toLocaleString();
};

function RiskRuleDetailModal({ open, rule, onClose }: RiskRuleDetailModalProps) {
  const token = useAppSelector((state) => state.auth.token);
  const [orders, setOrders] = useState<OrderItem[]>([]);
  const [ordersLoading, setOrdersLoading] = useState(false);
  const [ordersError, setOrdersError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    if (!open || !rule) {
      setOrders([]);
      setOrdersError(null);
      setOrdersLoading(false);
      return () => {
        cancelled = true;
      };
    }
    if (!token) {
      setOrders([]);
      setOrdersError('无法获取关联订单：缺少认证信息');
      setOrdersLoading(false);
      return () => {
        cancelled = true;
      };
    }

    setOrdersLoading(true);
    setOrdersError(null);
    void listOrders(token, { ruleId: rule.id, pageSize: 20, source: 'risk' })
      .then((result) => {
        if (cancelled) {
          return;
        }
        setOrders(result.items);
      })
      .catch((error) => {
        if (cancelled) {
          return;
        }
        if (error instanceof OrdersApiError) {
          setOrdersError(error.message);
        } else {
          setOrdersError('加载关联订单失败');
        }
      })
      .finally(() => {
        if (!cancelled) {
          setOrdersLoading(false);
        }
      });

    return () => {
      cancelled = true;
    };
  }, [open, rule, token]);

  return (
    <Modal
      open={open}
      onClose={onClose}
      title={rule ? `风险规则详情 · ${rule.symbol ?? '全局'}` : '风险规则详情'}
      subtitle="核查风控规则的阈值、仓位限制与最近触发情况"
      size="md"
    >
      {rule ? (
        <>
          <div className={styles.grid}>
            <div className={styles.card}>
              <span className={styles.label}>状态</span>
              <span className={styles.value}>{rule.enabled ? '启用' : '停用'}</span>
            </div>
            <div className={styles.card}>
              <span className={styles.label}>类型</span>
              <span className={styles.value}>
                {rule.type === 'atr_trailing'
                  ? 'ATR 跟踪'
                  : rule.type === 'trailing'
                    ? '跟踪'
                    : '固定'}
              </span>
            </div>
            <div className={styles.card}>
              <span className={styles.label}>止损偏移</span>
              <span className={styles.value}>{formatNumber(rule.stopLossOffset)}</span>
            </div>
            <div className={styles.card}>
              <span className={styles.label}>止盈偏移</span>
              <span className={styles.value}>{formatNumber(rule.takeProfitOffset)}</span>
            </div>
            <div className={styles.card}>
              <span className={styles.label}>跟踪距离</span>
              <span className={styles.value}>
                {rule.type === 'trailing' || rule.type === 'atr_trailing'
                  ? formatNumber(rule.trailingDistance)
                  : '—'}
              </span>
            </div>
            <div className={styles.card}>
              <span className={styles.label}>跟踪百分比</span>
              <span className={styles.value}>
                {rule.type === 'trailing' || rule.type === 'atr_trailing'
                  ? formatNumber(rule.trailingPercent, 3)
                  : '—'}
              </span>
            </div>
            <div className={styles.card}>
              <span className={styles.label}>ATR 倍数</span>
              <span className={styles.value}>
                {rule.type === 'atr_trailing' ? formatNumber(rule.atrMultiplier) : '—'}
              </span>
            </div>
            <div className={styles.card}>
              <span className={styles.label}>仓位限制</span>
              <span className={styles.value}>
                {rule.positionLimit
                  ? [
                      rule.positionLimit.maxNet != null ? `净 ${rule.positionLimit.maxNet}` : null,
                      rule.positionLimit.maxLong != null ? `多 ${rule.positionLimit.maxLong}` : null,
                      rule.positionLimit.maxShort != null ? `空 ${rule.positionLimit.maxShort}` : null
                    ]
                      .filter(Boolean)
                      .join(' / ') || '—'
                  : '—'}
              </span>
            </div>
            <div className={styles.card}>
              <span className={styles.label}>最新事件</span>
              <span className={styles.value}>
                {rule.metrics?.lastEventAt ? new Date(rule.metrics.lastEventAt).toLocaleString() : '—'}
              </span>
            </div>
            <div className={styles.card}>
              <span className={styles.label}>事件计数</span>
              <span className={styles.value}>{rule.metrics?.events ?? 0}</span>
            </div>
          </div>
          {rule.notes ? <div className={styles.notes}>{rule.notes}</div> : null}
          <section className={styles.ordersSection}>
            <div className={styles.ordersHeader}>
              <h4 className={styles.ordersTitle}>关联订单</h4>
              {ordersLoading ? <span className={styles.ordersStatus}>加载中…</span> : null}
            </div>
            {ordersError ? <div className={styles.error}>{ordersError}</div> : null}
            {!ordersLoading && !ordersError && orders.length === 0 ? (
              <div className={styles.ordersEmpty}>暂无关联订单记录</div>
            ) : null}
            {!ordersError && orders.length > 0 ? (
              <div className={styles.ordersTableWrapper}>
                <table className={styles.ordersTable}>
                  <thead>
                    <tr>
                      <th>订单号</th>
                      <th>方向</th>
                      <th>数量</th>
                      <th>价格</th>
                      <th>状态</th>
                      <th>更新时间</th>
                    </tr>
                  </thead>
                  <tbody>
                    {orders.map((order) => (
                      <tr key={`${order.id}-${order.updatedAt}`}>
                        <td>{order.id}</td>
                        <td>{formatSide(order.side)}</td>
                        <td>{formatQuantity(order.quantity)}</td>
                        <td>{formatNumber(order.price ?? null)}</td>
                        <td>{formatStatus(order.status)}</td>
                        <td>{formatDateTime(order.updatedAt)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : null}
          </section>
        </>
      ) : null}
    </Modal>
  );
}

export default RiskRuleDetailModal;
