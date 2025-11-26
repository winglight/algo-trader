import React from 'react';
import PanelCard from './PanelCard';
import type { StrategySignalTimelineItem } from '@features/dashboard/types';
import type { RequestStatus } from '@store/slices/strategiesSlice';
import styles from './TelemetryPanels.module.css';

interface SignalTimelinePanelProps {
  entries: StrategySignalTimelineItem[];
  status: RequestStatus;
  onRefresh?: () => void;
}

const SignalTimelinePanel: React.FC<SignalTimelinePanelProps> = ({ entries, status, onRefresh }) => {
  const orderedEntries = [...entries].sort((a, b) => a.timestamp.localeCompare(b.timestamp));
  return (
    <PanelCard
      title="Signal timeline"
      actionLabel={status === 'loading' ? 'Refreshing…' : 'Refresh'}
      onAction={status === 'loading' ? undefined : onRefresh}
    >
      {status === 'failed' ? <div className={styles.empty}>Unable to load signals.</div> : null}
      {orderedEntries.length === 0 ? (
        <div className={styles.empty}>No recent signals.</div>
      ) : (
        <ul className={styles.list}>
          {orderedEntries.map((entry, index) => {
            const riskRecord = entry.risk as Record<string, unknown> | null;
            const riskResult =
              riskRecord && typeof riskRecord.result === 'string'
                ? (riskRecord.result as string)
                : undefined;
            const riskDetails = riskResult
              ? [riskResult]
              : riskRecord
                ? Object.entries(riskRecord)
                    .map(([key, value]) => `${key}: ${value}`)
                    .filter(Boolean)
                : [];
            return (
              <li key={`${entry.timestamp}-${entry.side}-${index}`} className={styles.item}>
                <div className={styles.header}>
                  <div className={styles.stage}>{entry.stage ?? 'untracked'}</div>
                  <div className={styles.timestamp}>{entry.timestamp}</div>
                </div>
                <div className={styles.metaRow}>
                  <span className={styles.side}>{entry.side}</span>
                  {entry.quantity != null ? (
                    <span className={styles.quantity}>qty {entry.quantity}</span>
                  ) : null}
                  {riskDetails.length ? (
                    <span className={styles.metric}>
                      <strong>Risk</strong>
                      <span>{riskDetails.join(' • ')}</span>
                    </span>
                  ) : null}
                </div>
                {entry.notes ? <div className={styles.quantity}>{entry.notes}</div> : null}
              </li>
            );
          })}
        </ul>
      )}
    </PanelCard>
  );
};

export default SignalTimelinePanel;
