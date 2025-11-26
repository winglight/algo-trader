import React from 'react';
import PanelCard from './PanelCard';
import type { StrategyProcessingLogEntry } from '@features/dashboard/types';
import type { RequestStatus } from '@store/slices/strategiesSlice';
import styles from './TelemetryPanels.module.css';

interface ProcessingLogPanelProps {
  entries: StrategyProcessingLogEntry[];
  status: RequestStatus;
  onRefresh?: () => void;
}

const ProcessingLogPanel: React.FC<ProcessingLogPanelProps> = ({ entries, status, onRefresh }) => {
  return (
    <PanelCard
      title="Processing log"
      actionLabel={status === 'loading' ? 'Refreshing…' : 'Refresh'}
      onAction={status === 'loading' ? undefined : onRefresh}
    >
      {status === 'failed' ? <div className={styles.empty}>Unable to load processing log.</div> : null}
      {entries.length === 0 ? (
        <div className={styles.empty}>No processing steps recorded.</div>
      ) : (
        <ul className={styles.list}>
          {entries.map((entry, index) => (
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
                {entry.threshold != null ? (
                  <span className={styles.metric}>
                    <strong>Threshold</strong>
                    <span>{entry.comparison ?? '>='} {entry.threshold}</span>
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
          ))}
        </ul>
      )}
    </PanelCard>
  );
};

export default ProcessingLogPanel;
