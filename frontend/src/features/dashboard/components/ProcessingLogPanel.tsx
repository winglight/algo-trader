import React from 'react';
import PanelCard, { type PanelAction } from './PanelCard';
import type { StrategyProcessingLogEntry } from '@features/dashboard/types';
import type { RequestStatus } from '@store/slices/strategiesSlice';
import styles from './TelemetryPanels.module.css';

interface ProcessingLogPanelProps {
  entries: StrategyProcessingLogEntry[];
  status: RequestStatus;
  onRefresh?: () => void;
}

const ProcessingLogPanel: React.FC<ProcessingLogPanelProps> = ({ entries, status, onRefresh }) => {
  const orderedEntries = [...entries].sort((a, b) => a.timestamp.localeCompare(b.timestamp));
  const actions: PanelAction[] | undefined = onRefresh
    ? [
        {
          label: status === 'loading' ? 'Refreshing…' : 'Refresh',
          onClick: onRefresh,
          disabled: status === 'loading'
        }
      ]
    : undefined;
  const showLoading = status === 'loading';
  const hasEntries = orderedEntries.length > 0;
  const showEmpty = !showLoading && !hasEntries;
  return (
    <PanelCard title="Processing log" actions={actions}>
      <div className={styles.panelBody}>
        {status === 'failed' ? <div className={styles.empty}>Unable to load processing log.</div> : null}
        {showEmpty ? <div className={styles.empty}>No processing steps recorded.</div> : null}
        {hasEntries ? (
          <ul className={styles.list}>
            {orderedEntries.map((entry, index) => {
              const thresholdLabel =
                entry.threshold != null
                  ? `${entry.comparison ?? '>='} ${entry.threshold}`
                  : entry.comparison ?? null;
              return (
                <li key={`${entry.step}-${entry.timestamp}-${index}`} className={styles.item}>
                  <div className={styles.header}>
                    <div className={styles.stage}>{entry.stage ?? 'runtime'}</div>
                    <div className={styles.timestamp}>{entry.timestamp}</div>
                  </div>
                  <div className={styles.metaRow}>
                    <span className={styles.side}>{entry.step}</span>
                    {entry.metric != null ? (
                      <span className={styles.metric}>
                        <strong>Metric</strong>
                        <span>{entry.metric}</span>
                      </span>
                    ) : null}
                    {thresholdLabel ? (
                      <span className={styles.metric}>
                        <strong>Condition</strong>
                        <span>{thresholdLabel}</span>
                      </span>
                    ) : null}
                    {entry.passed != null ? (
                      <span className={entry.passed ? styles.pass : styles.fail}>
                        {entry.passed ? 'pass' : 'fail'}
                      </span>
                    ) : null}
                  </div>
                  {entry.details ? (
                    <div className={styles.quantity}>{JSON.stringify(entry.details)}</div>
                  ) : null}
                </li>
              );
            })}
          </ul>
        ) : null}
        {showLoading && !hasEntries ? (
          <div className={styles.skeletonList}>
            {[0, 1, 2].map((key) => (
              <div key={key} className={styles.skeletonItem}>
                <div className={styles.skeletonLine} style={{ width: '26%' }} />
                <div className={styles.skeletonMetaRow}>
                  <div className={styles.skeletonPill} style={{ width: '18%' }} />
                  <div className={styles.skeletonPill} style={{ width: '20%' }} />
                  <div className={styles.skeletonPill} style={{ width: '12%' }} />
                </div>
                <div className={styles.skeletonLine} style={{ width: '40%' }} />
              </div>
            ))}
          </div>
        ) : null}
        {showLoading ? <div className={styles.loadingOverlay} aria-label="Refreshing telemetry" /> : null}
      </div>
    </PanelCard>
  );
};

export default ProcessingLogPanel;
