import { useMemo, useState } from 'react';
import { Heading, PanelCard, Text } from '@ui-kit';
import { testNewsSource } from '../../../../services/newsService';
import type { NewsSourceConfig, NewsSourceTestResponse } from '../types';
import styles from './IbDiagnosticsPanel.module.css';

interface IbDiagnosticsPanelProps {
  sources: NewsSourceConfig[];
}

function IbDiagnosticsPanel({ sources }: IbDiagnosticsPanelProps) {
  const ibSources = useMemo(
    () => sources.filter((source) => source.type.toLowerCase() === 'ib'),
    [sources]
  );

  const [sourceId, setSourceId] = useState<string>(ibSources[0]?.source_id ?? '');
  const [symbol, setSymbol] = useState('NQ');
  const [provider, setProvider] = useState('BRFG');
  const [running, setRunning] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<NewsSourceTestResponse | null>(null);

  const runDiagnostics = async () => {
    const resolvedSource = sourceId || ibSources[0]?.source_id;
    if (!resolvedSource) {
      return;
    }
    setRunning(true);
    setError(null);
    setResult(null);

    try {
      const response = await testNewsSource({
        source_id: resolvedSource,
        limit: 10,
        sample_size: 5,
        params: {
          symbols: [symbol.trim().toUpperCase()],
          providers: provider.trim() ? [provider.trim().toUpperCase()] : undefined,
          diagnostic_mode: true
        }
      });
      setResult(response);
    } catch (diagnosticError) {
      console.warn('IB diagnostics failed', diagnosticError);
      setError('Failed to run IB diagnostics test.');
    } finally {
      setRunning(false);
    }
  };

  if (ibSources.length === 0) {
    return (
      <PanelCard title="IB diagnostics">
        <Text tone="muted">No IB source configured. Add one in the Sources panel.</Text>
      </PanelCard>
    );
  }

  return (
    <PanelCard title="IB diagnostics">
      <div className={styles.formGrid}>
        <label>
          Source
          <select value={sourceId} onChange={(event) => setSourceId(event.target.value)}>
            {ibSources.map((item) => (
              <option key={item.source_id} value={item.source_id}>
                {item.source_id}
              </option>
            ))}
          </select>
        </label>
        <label>
          Symbol
          <input value={symbol} onChange={(event) => setSymbol(event.target.value)} placeholder="NQ" />
        </label>
        <label>
          Provider
          <input
            value={provider}
            onChange={(event) => setProvider(event.target.value)}
            placeholder="BRFG"
          />
        </label>
      </div>
      <div className={styles.actions}>
        <button type="button" onClick={() => void runDiagnostics()} disabled={running}>
          {running ? 'Running…' : 'Run diagnostics'}
        </button>
      </div>
      {error ? <Text tone="muted">{error}</Text> : null}
      {result ? (
        <div className={styles.resultBlock}>
          <Heading as="h4" level="subsection">
            Result
          </Heading>
          <Text tone="muted">
            {result.status} | {result.fetched_count} records | {Math.round(result.latency_ms)} ms
          </Text>
          {result.samples.length > 0 ? (
            <ul>
              {result.samples.map((item) => (
                <li key={`${item.source}-${item.published_at}-${item.title}`}>{item.title}</li>
              ))}
            </ul>
          ) : (
            <Text tone="muted">No sample headlines returned.</Text>
          )}
          <Heading as="h4" level="subsection">
            Diagnostics payload
          </Heading>
          <pre className={styles.json}>{JSON.stringify(result.diagnostics, null, 2)}</pre>
        </div>
      ) : null}
    </PanelCard>
  );
}

export default IbDiagnosticsPanel;
