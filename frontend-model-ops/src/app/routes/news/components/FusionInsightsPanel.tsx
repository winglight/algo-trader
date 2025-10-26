import { useEffect, useState } from 'react';
import { PanelCard, Heading, Text } from '@ui-kit';
import { modelOpsClient } from '../../../../services/api/client';
import type { ModelMetadata, NewsOverviewResponse } from '../types';
import styles from './FusionInsightsPanel.module.css';

interface FusionDefaults {
  horizon: string;
  lookback: string;
  fusionStrategy: string;
  window: string;
}

interface DefaultsResponse {
  defaults: FusionDefaults;
}

interface FusionInsightsPanelProps {
  overview: NewsOverviewResponse | null;
}

function FusionInsightsPanel({ overview }: FusionInsightsPanelProps) {
  const [defaults, setDefaults] = useState<FusionDefaults | null>(null);
  const [error, setError] = useState<string | null>(null);

  const activeModel: ModelMetadata | null = overview?.active_model ?? null;

  useEffect(() => {
    async function loadDefaults() {
      try {
        const response = await modelOpsClient.get<DefaultsResponse>('fusion/defaults');
        setDefaults(response.defaults);
      } catch (loadError) {
        console.warn('Failed to load fusion defaults', loadError);
        setError('Trend fusion defaults unavailable.');
      }
    }

    void loadDefaults();
  }, []);

  const latency = activeModel?.metrics?.latency_ms ?? activeModel?.metrics?.latency ?? null;

  return (
    <PanelCard title="Cross-service fusion insights">
      <div className={styles.wrapper}>
        <section>
          <Heading as="h4" level="subsection">
            Active news model
          </Heading>
          {activeModel ? (
            <dl className={styles.definitionList}>
              <div>
                <dt>Version</dt>
                <dd>{activeModel.version}</dd>
              </div>
              <div>
                <dt>Registered</dt>
                <dd>{new Date(activeModel.registered_at).toLocaleString()}</dd>
              </div>
              {latency !== null ? (
                <div>
                  <dt>Latency (ms)</dt>
                  <dd>{latency}</dd>
                </div>
              ) : null}
            </dl>
          ) : (
            <Text tone="muted">Activate a news model to coordinate fusion rollouts.</Text>
          )}
        </section>
        <section>
          <Heading as="h4" level="subsection">
            Trend fusion defaults
          </Heading>
          {defaults ? (
            <dl className={styles.definitionList}>
              <div>
                <dt>Strategy</dt>
                <dd>{defaults.fusionStrategy}</dd>
              </div>
              <div>
                <dt>Window</dt>
                <dd>{defaults.window}</dd>
              </div>
              <div>
                <dt>Lookback</dt>
                <dd>{defaults.lookback}</dd>
              </div>
              <div>
                <dt>Horizon</dt>
                <dd>{defaults.horizon}</dd>
              </div>
            </dl>
          ) : error ? (
            <Text tone="muted">{error}</Text>
          ) : (
            <Text tone="muted">Loading fusion defaults…</Text>
          )}
        </section>
      </div>
      <div className={styles.summary}>
        <Heading as="h4" level="subsection">
          Deployment checklist
        </Heading>
        <ul>
          <li>
            <span>Pending training jobs</span>
            <strong>{overview?.pending_training_jobs ?? 0}</strong>
          </li>
          <li>
            <span>Coordinate latency budgets with trend fusion window to avoid queueing delays.</span>
          </li>
          <li>
            <span>Activate aligned versions across services before toggling fusion defaults.</span>
          </li>
        </ul>
      </div>
    </PanelCard>
  );
}

export default FusionInsightsPanel;
