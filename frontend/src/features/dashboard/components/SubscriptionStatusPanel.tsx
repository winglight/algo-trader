import React from 'react';
import PanelCard, { type PanelAction } from './PanelCard';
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
  const subtitle = refreshedAt ? `Updated ${refreshedAt}` : 'No subscription updates yet';
  const sortedEntries = [...entries].sort((a, b) => {
    const left = a.refreshedAt ?? a.subscribedAt ?? '';
    const right = b.refreshedAt ?? b.subscribedAt ?? '';
    return right.localeCompare(left);
  });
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
  const hasEntries = sortedEntries.length > 0;
  const showEmpty = !showLoading && !hasEntries;
  return (
    <PanelCard title="Subscription status" actions={actions} headerMeta={<span className={styles.subtitle}>{subtitle}</span>}>
      <div className={styles.panelBody}>
        {status === 'failed' ? (
          <div className={styles.empty}>Unable to load subscription status.</div>
        ) : null}
        {showEmpty ? <div className={styles.empty}>No active subscriptions.</div> : null}
        {hasEntries ? (
          <ul className={styles.list}>
            {sortedEntries.map((entry, index) => (
              <li key={`${entry.symbol ?? 'unknown'}-${entry.interval ?? 'interval'}-${index}`} className={styles.item}>
                <div className={styles.header}>
                  <div>
                    <div className={styles.side}>{entry.symbol ?? 'Unknown symbol'}</div>
                    <div className={styles.quantity}>{entry.interval ? `${entry.interval} timeframe` : 'No timeframe set'}</div>
                  </div>
                  {entry.refreshedAt ? (
                    <span className={styles.timestamp}>Updated {entry.refreshedAt}</span>
                  ) : null}
                </div>
                <div className={styles.metaRow}>
                  <div className={styles.metric}>
                    <strong>Refreshed</strong>
                    <span>{entry.refreshedAt ?? 'pending'}</span>
                  </div>
                  <div className={styles.metric}>
                    <strong>Subscribed</strong>
                    <span>{entry.subscribedAt ?? 'pending'}</span>
                  </div>
                </div>
              </li>
            ))}
          </ul>
        ) : null}
        {showLoading && !hasEntries ? (
          <div className={styles.skeletonList}>
            {[0, 1].map((key) => (
              <div key={key} className={styles.skeletonItem}>
                <div className={styles.skeletonLine} style={{ width: '32%' }} />
                <div className={styles.skeletonMetaRow}>
                  <div className={styles.skeletonPill} style={{ width: '28%' }} />
                  <div className={styles.skeletonPill} style={{ width: '34%' }} />
                </div>
              </div>
            ))}
          </div>
        ) : null}
        {showLoading ? <div className={styles.loadingOverlay} aria-label="Refreshing telemetry" /> : null}
      </div>
    </PanelCard>
  );
};

export default SubscriptionStatusPanel;
