import Modal from './Modal';
import styles from './RiskRuleDetailModal.module.css';
import type { RiskRuleItem } from '@features/dashboard/types';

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

function RiskRuleDetailModal({ open, rule, onClose }: RiskRuleDetailModalProps) {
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
              <span className={styles.value}>{rule.type === 'trailing' ? '跟踪' : '固定'}</span>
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
              <span className={styles.value}>{rule.type === 'trailing' ? formatNumber(rule.trailingDistance) : '—'}</span>
            </div>
            <div className={styles.card}>
              <span className={styles.label}>跟踪百分比</span>
              <span className={styles.value}>{rule.type === 'trailing' ? formatNumber(rule.trailingPercent, 3) : '—'}</span>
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
        </>
      ) : null}
    </Modal>
  );
}

export default RiskRuleDetailModal;
