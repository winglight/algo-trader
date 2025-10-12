import PanelCard from './PanelCard';
import styles from './RiskRulesPanel.module.css';
import type { RiskRuleItem } from '../types';

interface RiskRulesPanelProps {
  rules: RiskRuleItem[];
  onViewRule: (rule: RiskRuleItem) => void;
  onRefresh?: () => void;
}

const formatNumber = (value?: number | null, digits = 2): string => {
  if (typeof value !== 'number' || Number.isNaN(value)) {
    return '-';
  }
  return value.toFixed(digits);
};

const formatPercent = (value?: number | null): string => {
  if (typeof value !== 'number' || Number.isNaN(value)) {
    return '-';
  }
  return `${(value * 100).toFixed(1)}%`;
};

const formatPositionLimit = (limit: RiskRuleItem['positionLimit']): string => {
  if (!limit) {
    return '-';
  }
  const parts: string[] = [];
  if (typeof limit.maxNet === 'number') {
    parts.push(`净 ${limit.maxNet}`);
  }
  if (typeof limit.maxLong === 'number') {
    parts.push(`多 ${limit.maxLong}`);
  }
  if (typeof limit.maxShort === 'number') {
    parts.push(`空 ${limit.maxShort}`);
  }
  return parts.length ? parts.join(' / ') : '-';
};

const formatLastEvent = (timestamp?: string | null): string => {
  if (!timestamp) {
    return '—';
  }
  const date = new Date(timestamp);
  if (Number.isNaN(date.getTime())) {
    return '—';
  }
  return date.toLocaleString();
};

function RiskRulesPanel({ rules, onViewRule, onRefresh }: RiskRulesPanelProps) {
  return (
    <PanelCard
      title="风险规则"
      subtitle="规则状态与仓位控制"
      actions={[onRefresh ? { label: '刷新', onClick: onRefresh } : null].filter(Boolean) as { label: string; onClick?: () => void }[]}
    >
      <div className={styles.tableWrapper}>
        <table className={styles.table}>
          <thead>
            <tr>
              <th>合约</th>
              <th>状态</th>
              <th>类型</th>
              <th>仓位限制</th>
              <th>止损偏移</th>
              <th>止盈偏移</th>
              <th>跟踪参数</th>
              <th>最近事件</th>
              <th>事件数</th>
            </tr>
          </thead>
          <tbody>
            {rules.map((rule) => (
              <tr key={rule.id}>
                <td>
                  <button type="button" className={styles.ruleButton} onClick={() => onViewRule(rule)}>
                    {rule.symbol ?? '全局'}
                  </button>
                </td>
                <td className={rule.enabled ? styles.enabled : styles.disabled}>
                  {rule.enabled ? '启用' : '停用'}
                </td>
                <td>
                  <span className={styles.ruleType}>{rule.type === 'trailing' ? '跟踪' : '固定'}</span>
                </td>
                <td>{formatPositionLimit(rule.positionLimit)}</td>
                <td>{formatNumber(rule.stopLossOffset)}</td>
                <td>{formatNumber(rule.takeProfitOffset)}</td>
                <td>
                  {rule.type === 'trailing'
                    ? [formatNumber(rule.trailingDistance), formatPercent(rule.trailingPercent)]
                        .filter((value) => value !== '-')
                        .join(' / ') || '—'
                    : '—'}
                </td>
                <td>{formatLastEvent(rule.metrics?.lastEventAt)}</td>
                <td>{rule.metrics?.events ?? 0}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </PanelCard>
  );
}

export default RiskRulesPanel;
