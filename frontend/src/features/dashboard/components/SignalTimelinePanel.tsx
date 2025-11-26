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
  return (
    <PanelCard
      title="Signal timeline"
      actionLabel={status === 'loading' ? 'Refreshing…' : 'Refresh'}
      onAction={status === 'loading' ? undefined : onRefresh}
    >
      {status === 'failed' ? <div className={styles.empty}>Unable to load signals.</div> : null}
      {entries.length === 0 ? (
        <div className={styles.empty}>No recent signals.</div>
      ) : (
        <ul className={styles.list}>
          {entries.map((entry, index) => (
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
                {entry.risk ? (
                  <span className={styles.metric}>
                    <strong>Risk</strong>
                    <span>{Object.values(entry.risk).join(' • ') || 'n/a'}</span>
                  </span>
                ) : null}
              </div>
              {entry.notes ? <div className={styles.quantity}>{entry.notes}</div> : null}
            </li>
          ))}
        </ul>
      )}
    </PanelCard>
  );
};

export default SignalTimelinePanel;
