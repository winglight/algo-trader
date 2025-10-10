import PanelCard from './PanelCard';
import styles from './RiskRulesPanel.module.css';
import { RiskRuleItem } from '../types';

interface RiskRulesPanelProps {
  rules: RiskRuleItem[];
}

function RiskRulesPanel({ rules }: RiskRulesPanelProps) {
  return (
    <PanelCard
      title="风险规则"
      subtitle="止损/止盈与ATR参数"
      actions={[{ label: '新增规则' }]}
    >
      <div className={styles.tableWrapper}>
        <table className={styles.table}>
          <thead>
            <tr>
              <th>合约</th>
              <th>类型</th>
              <th>止损</th>
              <th>止盈</th>
              <th>ATR 倍数</th>
              <th>状态</th>
              <th>更新时间</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            {rules.map((rule) => (
              <tr key={rule.id}>
                <td>{rule.symbol}</td>
                <td>
                  <span className={styles.ruleType}>
                    {rule.ruleType === 'trailing' ? '跟踪' : '固定'}
                  </span>
                </td>
                <td>{rule.stopLoss.toFixed(2)}</td>
                <td>{rule.takeProfit.toFixed(2)}</td>
                <td>{rule.atrMultiplier ? rule.atrMultiplier.toFixed(1) : '-'}</td>
                <td className={rule.enabled ? styles.enabled : styles.disabled}>
                  {rule.enabled ? '启用' : '停用'}
                </td>
                <td>{new Date(rule.updatedAt).toLocaleTimeString()}</td>
                <td>
                  <button type="button" className={styles.toggleButton}>
                    {rule.enabled ? '禁用' : '启用'}
                  </button>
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
