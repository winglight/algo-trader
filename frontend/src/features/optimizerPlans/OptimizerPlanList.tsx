import { Link } from 'react-router-dom';
import type { OptimizerPlan } from './types';
import { getStrategyLabel } from './utils';
import styles from './OptimizerPlanList.module.css';

interface OptimizerPlanListProps {
  plans: OptimizerPlan[];
  selectedId: string | null;
  onSelect?: (planId: string) => void;
  onCreate?: () => void;
}

const formatDateTime = (value: string | null): string => {
  if (!value) {
    return '—';
  }
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return value;
  }
  return date.toISOString();
};

function OptimizerPlanList({ plans, selectedId, onSelect, onCreate }: OptimizerPlanListProps) {
  return (
    <div className={styles.wrapper}>
      <div className={styles.header}>
        <h2 className={styles.title}>优化计划</h2>
        <button type="button" className={styles.createButton} onClick={onCreate}>
          新建计划
        </button>
      </div>
      {plans.length === 0 ? (
        <p className={styles.empty}>暂无优化计划，请点击“新建计划”创建。</p>
      ) : (
        <table className={styles.table}>
          <thead>
            <tr>
              <th>名称</th>
              <th>策略</th>
              <th>标的</th>
              <th>状态</th>
              <th>最近运行</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            {plans.map((plan) => {
              const isSelected = plan.id === selectedId;
              return (
                <tr
                  key={plan.id}
                  className={isSelected ? styles.selectedRow : undefined}
                  onClick={() => onSelect?.(plan.id)}
                >
                  <td>{plan.name}</td>
                  <td>{getStrategyLabel(plan.strategy)}</td>
                  <td>{plan.symbol}</td>
                  <td>
                    <span className={plan.isActive ? styles.active : styles.inactive}>
                      {plan.isActive ? '已启动' : '未启动'}
                    </span>
                  </td>
                  <td>{formatDateTime(plan.lastRunAt)}</td>
                  <td>
                    <Link to={`/optimizer/plans/${plan.id}`} className={styles.link}>
                      查看详情
                    </Link>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      )}
    </div>
  );
}

export default OptimizerPlanList;
