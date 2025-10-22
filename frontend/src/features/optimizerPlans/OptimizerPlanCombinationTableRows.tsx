import { memo } from 'react';
import type {
  OptimizerPlanCombinationAggregateEntry,
  OptimizerPlanCombinationFieldValue
} from './types';
import styles from './OptimizerPlanDetail.module.css';

interface CombinationTableRowsProps {
  entries: OptimizerPlanCombinationAggregateEntry[];
  metricFields: string[];
  summaryFields: string[];
  horizonKeys: string[];
  horizonFieldMap: Record<string, string[]>;
  formatValue: (value: OptimizerPlanCombinationFieldValue) => string;
}

const OptimizerPlanCombinationTableRows = ({
  entries,
  metricFields,
  summaryFields,
  horizonKeys,
  horizonFieldMap,
  formatValue
}: CombinationTableRowsProps) => {
  if (entries.length === 0) {
    return null;
  }

  return (
    <>
      {entries.map((combo) => (
        <tr
          key={`${combo.taskId}-${combo.combinationIndex ?? 'n/a'}-${combo.completedAt ?? 'pending'}`}
        >
          <td className={`${styles.dataCell} ${styles.indexColumn}`}>
            {combo.combinationIndex ?? '—'}
          </td>
          <td className={`${styles.dataCell} ${styles.taskColumn}`}>{combo.taskId}</td>
          {metricFields.map((field) => {
            const value =
              field === 'score' && typeof combo.score === 'number'
                ? combo.score
                : combo.metrics[field] ?? null;
            return (
              <td
                key={`${combo.taskId}-${combo.combinationIndex ?? 'n/a'}-metric-${field}`}
                className={`${styles.dataCell} ${styles.numericCell}`}
              >
                {formatValue(value ?? null)}
              </td>
            );
          })}
          {summaryFields.map((field) => (
            <td
              key={`${combo.taskId}-${combo.combinationIndex ?? 'n/a'}-summary-${field}`}
              className={`${styles.dataCell} ${styles.numericCell}`}
            >
              {formatValue(combo.summary[field] ?? null)}
            </td>
          ))}
          {horizonKeys.flatMap((horizon) => {
            const fields = horizonFieldMap[horizon] ?? [];
            const metrics = combo.horizons[horizon] ?? {};
            return fields.map((field) => (
              <td
                key={`${combo.taskId}-${combo.combinationIndex ?? 'n/a'}-${horizon}-${field}`}
                className={`${styles.dataCell} ${styles.numericCell}`}
              >
                {formatValue(metrics[field] ?? null)}
              </td>
            ));
          })}
        </tr>
      ))}
    </>
  );
};

export default memo(OptimizerPlanCombinationTableRows);
