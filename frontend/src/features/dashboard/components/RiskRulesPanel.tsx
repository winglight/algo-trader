import clsx from 'clsx';
import PanelCard, { PanelAction } from './PanelCard';
import styles from './RiskRulesPanel.module.css';
import type { RiskRuleItem } from '../types';

interface RiskRulesPanelProps {
  rules: RiskRuleItem[];
  onViewRule: (rule: RiskRuleItem) => void;
  onEditRule?: (rule: RiskRuleItem) => void;
  onToggleRule?: (rule: RiskRuleItem) => void;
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

const formatRuleTypeLabel = (rule: RiskRuleItem): string => {
  if (rule.type === 'atr_trailing') {
    return 'ATR 跟踪';
  }
  return rule.type === 'trailing' ? '价格跟踪' : '固定';
};

function RiskRulesPanel({ rules, onViewRule, onEditRule, onToggleRule, onRefresh }: RiskRulesPanelProps) {
  const actions: PanelAction[] = [onRefresh ? { label: '刷新', onClick: onRefresh } : null].filter(Boolean) as PanelAction[];

  return (
    <PanelCard title="风险规则" actions={actions}>
      <div className={styles.tableScroller}>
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
              <th>操作</th>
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
                <td>{formatRuleTypeLabel(rule)}</td>
                <td>{formatPositionLimit(rule.positionLimit)}</td>
                <td>{formatNumber(rule.stopLossOffset)}</td>
                <td>{formatNumber(rule.takeProfitOffset)}</td>
                <td>
                  {rule.type === 'trailing'
                    ? [formatNumber(rule.trailingDistance), formatPercent(rule.trailingPercent)]
                        .filter((value) => value !== '-')
                        .join(' / ') || '—'
                    : rule.type === 'atr_trailing'
                      ? [
                          formatNumber(rule.trailingDistance),
                          formatPercent(rule.trailingPercent),
                          rule.atrMultiplier != null && !Number.isNaN(rule.atrMultiplier)
                            ? `ATR×${formatNumber(rule.atrMultiplier)}`
                            : '-' 
                        ]
                          .filter((value) => value && value !== '-')
                          .join(' / ') || '—'
                      : '—'}
                </td>
                <td>{formatLastEvent(rule.metrics?.lastEventAt)}</td>
                <td>{rule.metrics?.events ?? 0}</td>
                <td>
                  <div className={styles.rowActions}>
                    <button type="button" className={styles.actionButton} onClick={() => onViewRule(rule)}>
                      详情
                    </button>
                    {onEditRule ? (
                      <button type="button" className={styles.actionButton} onClick={() => onEditRule(rule)}>
                        编辑
                      </button>
                    ) : null}
                    {onToggleRule ? (
                      <button
                        type="button"
                        className={clsx(
                          styles.actionButton,
                          rule.enabled ? styles.toggleDisable : styles.toggleEnable
                        )}
                        onClick={() => onToggleRule(rule)}
                      >
                        {rule.enabled ? '停用' : '启用'}
                      </button>
                    ) : null}
                  </div>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </PanelCard>
  );
}

export default RiskRulesPanel;
