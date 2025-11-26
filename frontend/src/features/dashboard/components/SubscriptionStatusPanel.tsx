import React from 'react';
import PanelCard from './PanelCard';
import type { StrategySubscriptionStatusEntry } from '@features/dashboard/types';
import type { RequestStatus } from '@store/slices/strategiesSlice';
import styles from './TelemetryPanels.module.css';

interface SubscriptionStatusPanelProps {
  entries: StrategySubscriptionStatusEntry[];
  status: RequestStatus;
  refreshedAt?: string | null;
  onRefresh?: () => void;
}

const SubscriptionStatusPanel: React.FC<SubscriptionStatusPanelProps> = ({
  entries,
  status,
  refreshedAt,
  onRefresh
}) => {
  const subtitle = refreshedAt ? `Updated ${refreshedAt}` : undefined;
  return (
    <PanelCard
      title="Subscription status"
      subtitle={subtitle}
      actionLabel={status === 'loading' ? 'Refreshing…' : 'Refresh'}
      onAction={status === 'loading' ? undefined : onRefresh}
    >
      {status === 'failed' ? (
        <div className={styles.empty}>Unable to load subscription status.</div>
      ) : null}
      {entries.length === 0 ? (
        <div className={styles.empty}>No active subscriptions.</div>
      ) : (
        <ul className={styles.list}>
          {entries.map((entry, index) => (
            <li key={`${entry.symbol ?? 'unknown'}-${entry.interval ?? 'interval'}-${index}`} className={styles.item}>
              <div className={styles.header}>
                <div>
                  <div className={styles.side}>{entry.symbol ?? 'Unknown symbol'}</div>
                  <div className={styles.quantity}>{entry.interval ?? 'n/a'} interval</div>
                </div>
                {entry.subscribedAt ? (
                  <span className={styles.timestamp}>Started {entry.subscribedAt}</span>
                ) : null}
              </div>
              <div className={styles.metaRow}>
                <div className={styles.metric}>
                  <strong>Refreshed</strong>
                  <span>{entry.refreshedAt ?? 'pending'}</span>
                </div>
              </div>
            </li>
          ))}
        </ul>
      )}
    </PanelCard>
  );
};

export default SubscriptionStatusPanel;
