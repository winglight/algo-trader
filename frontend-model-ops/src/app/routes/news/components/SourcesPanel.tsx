import { useEffect, useMemo, useState } from 'react';
import { Heading, PanelCard, Text } from '@ui-kit';
import { testNewsSource, updateNewsSources } from '../../../../services/newsService';
import type { NewsSourceConfig, NewsSourceTestResponse } from '../types';
import styles from './SourcesPanel.module.css';

interface SourcesPanelProps {
  sources: NewsSourceConfig[];
  loading: boolean;
  error: string | null;
  onRefresh: () => Promise<void>;
  onSourcesUpdated: (sources: NewsSourceConfig[]) => void;
}

function SourcesPanel({
  sources,
  loading,
  error,
  onRefresh,
  onSourcesUpdated
}: SourcesPanelProps) {
  const [draft, setDraft] = useState<NewsSourceConfig[]>(sources);
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const [runningTests, setRunningTests] = useState<Record<string, boolean>>({});
  const [testResults, setTestResults] = useState<Record<string, NewsSourceTestResponse>>({});

  useEffect(() => {
    setDraft(sources);
  }, [sources]);

  const hasChanges = useMemo(() => JSON.stringify(draft) !== JSON.stringify(sources), [draft, sources]);

  const toggleEnabled = (sourceId: string) => {
    setDraft((current) =>
      current.map((item) =>
        item.source_id === sourceId
          ? {
              ...item,
              enabled: !item.enabled
            }
          : item
      )
    );
  };

  const saveSources = async () => {
    setSaving(true);
    setMessage(null);
    try {
      const response = await updateNewsSources(draft);
      onSourcesUpdated(response.sources ?? []);
      setMessage('Saved source configuration.');
    } catch (saveError) {
      console.warn('Failed to update sources', saveError);
      setMessage('Failed to save source configuration.');
    } finally {
      setSaving(false);
    }
  };

  const runTest = async (sourceId: string) => {
    setRunningTests((current) => ({ ...current, [sourceId]: true }));
    setMessage(null);
    try {
      const result = await testNewsSource({ source_id: sourceId, limit: 5, sample_size: 3 });
      setTestResults((current) => ({ ...current, [sourceId]: result }));
      await onRefresh();
    } catch (testError) {
      console.warn('Failed to test source', testError);
      setMessage(`Failed to test source ${sourceId}.`);
    } finally {
      setRunningTests((current) => ({ ...current, [sourceId]: false }));
    }
  };

  return (
    <PanelCard title="Sources">
      <div className={styles.actions}>
        <button type="button" onClick={() => void onRefresh()} disabled={loading}>
          Reload
        </button>
        <button type="button" onClick={() => void saveSources()} disabled={saving || !hasChanges}>
          Save changes
        </button>
      </div>
      {error ? <Text tone="muted">{error}</Text> : null}
      {message ? <Text tone="muted">{message}</Text> : null}
      <div className={styles.tableWrapper}>
        <table className={styles.table}>
          <thead>
            <tr>
              <th>Source</th>
              <th>Type</th>
              <th>Enabled</th>
              <th>Schedule</th>
              <th>Last run</th>
              <th>Health</th>
              <th>Action</th>
            </tr>
          </thead>
          <tbody>
            {draft.map((source) => {
              const intervalSeconds = Number(
                source.schedule?.interval_seconds ?? source.schedule?.intervalSeconds ?? source.interval_seconds
              );
              const status = source.runtime_status;
              return (
                <tr key={source.source_id}>
                  <td>
                    <div className={styles.sourceCell}>
                      <strong>{source.source_id}</strong>
                      {source.name ? <span>{source.name}</span> : null}
                    </div>
                  </td>
                  <td>{source.type}</td>
                  <td>
                    <input
                      type="checkbox"
                      checked={source.enabled}
                      onChange={() => toggleEnabled(source.source_id)}
                    />
                  </td>
                  <td>{Number.isFinite(intervalSeconds) ? `${intervalSeconds}s` : '-'}</td>
                  <td>{status?.last_run_at ? new Date(status.last_run_at).toLocaleString() : '-'}</td>
                  <td>
                    <span className={status?.healthy ? styles.ok : styles.error}>
                      {status?.healthy ? 'healthy' : 'degraded'}
                    </span>
                  </td>
                  <td>
                    <button
                      type="button"
                      onClick={() => void runTest(source.source_id)}
                      disabled={runningTests[source.source_id]}
                    >
                      {runningTests[source.source_id] ? 'Testing…' : 'Test'}
                    </button>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      {Object.entries(testResults).length > 0 ? (
        <section className={styles.results}>
          <Heading as="h4" level="subsection">
            Recent test results
          </Heading>
          <ul>
            {Object.entries(testResults).map(([sourceId, result]) => (
              <li key={sourceId}>
                <strong>{sourceId}</strong>: {result.status} ({result.fetched_count} records, {Math.round(result.latency_ms)} ms)
              </li>
            ))}
          </ul>
        </section>
      ) : null}
    </PanelCard>
  );
}

export default SourcesPanel;
