import { useEffect, useMemo, useState } from 'react';
import { PanelCard, Heading, Text } from '@ui-kit';
import { modelOpsClient } from '../../../services/api/client';
import styles from './ObservabilityCenter.module.css';

interface MetricPoint {
  timestamp: string;
  value: number;
}

interface TrendSeries {
  label: string;
  points: MetricPoint[];
}

interface MetricsResponse {
  durations: TrendSeries[];
  failures: TrendSeries[];
  artifacts: { name: string; path: string; size?: number }[];
}

function Sparkline({ series, colour }: { series: TrendSeries; colour: string }) {
  const points = useMemo(() => {
    if (!series.points.length) {
      return '';
    }
    const values = series.points.map((point) => point.value);
    const max = Math.max(...values);
    const min = Math.min(...values);
    const range = max - min || 1;
    return series.points
      .map((point, index) => {
        const x = (index / Math.max(series.points.length - 1, 1)) * 100;
        const y = 100 - ((point.value - min) / range) * 100;
        return `${x},${y}`;
      })
      .join(' ');
  }, [series.points]);

  return (
    <svg className={styles.sparkline} viewBox="0 0 100 100" preserveAspectRatio="none" role="img">
      <polyline points={points} fill="none" stroke={colour} strokeWidth={2} />
    </svg>
  );
}

function ObservabilityCenter() {
  const [rawMetrics, setRawMetrics] = useState('');
  const [metrics, setMetrics] = useState<MetricsResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [isCopying, setIsCopying] = useState(false);

  useEffect(() => {
    async function loadMetrics() {
      try {
        const [raw, structured] = await Promise.all([
          modelOpsClient.get<string>('metrics', {
            responseType: 'text',
            headers: { Accept: 'text/plain' }
          }),
          modelOpsClient.get<MetricsResponse>('metrics/structured')
        ]);
        setRawMetrics(raw);
        setMetrics(structured);
        setError(null);
      } catch (err) {
        console.warn('Failed to load observability metrics', err);
        setError('Unable to load metrics from the model ops API.');
      }
    }

    void loadMetrics();
    const interval = setInterval(() => void loadMetrics(), 30000);
    return () => clearInterval(interval);
  }, []);

  async function copyArtifacts() {
    if (!metrics) {
      return;
    }
    try {
      setIsCopying(true);
      await navigator.clipboard.writeText(
        metrics.artifacts.map((artifact) => `${artifact.name}: ${artifact.path}`).join('\n')
      );
      setTimeout(() => setIsCopying(false), 1500);
    } catch (err) {
      console.warn('Clipboard copy failed', err);
      setIsCopying(false);
    }
  }

  return (
    <div className={styles.wrapper}>
      <PanelCard title="Prometheus counters">
        {error ? (
          <Text className={styles.error}>{error}</Text>
        ) : (
          <pre className={styles.metricsBlock}>
            {rawMetrics || '# Metrics stream empty. Check Prometheus scrape configuration.'}
          </pre>
        )}
      </PanelCard>
      <PanelCard title="Trend charts">
        {metrics ? (
          <div className={styles.trendGrid}>
            <section className={styles.trendCard}>
              <Heading as="h3" level="subsection">Duration (seconds)</Heading>
              {metrics.durations.length ? (
                metrics.durations.map((series) => (
                  <div key={series.label} className={styles.sparklineRow}>
                    <Text tone="muted">{series.label}</Text>
                    <Sparkline series={series} colour="#1f6fe5" />
                  </div>
                ))
              ) : (
                <Text tone="muted">No duration metrics streamed yet.</Text>
              )}
            </section>
            <section className={styles.trendCard}>
              <Heading as="h3" level="subsection">Failures</Heading>
              {metrics.failures.length ? (
                metrics.failures.map((series) => (
                  <div key={series.label} className={styles.sparklineRow}>
                    <Text tone="muted">{series.label}</Text>
                    <Sparkline series={series} colour="#c53b2d" />
                  </div>
                ))
              ) : (
                <Text tone="muted">No failure metrics reported.</Text>
              )}
            </section>
          </div>
        ) : (
          <Text tone="muted">Loading trend data…</Text>
        )}
      </PanelCard>
      <PanelCard
        title="Artefact catalogue"
        footer={
          <button type="button" className={styles.copyButton} onClick={copyArtifacts} disabled={!metrics}>
            {isCopying ? 'Copied!' : 'Copy paths to clipboard'}
          </button>
        }
      >
        {metrics?.artifacts.length ? (
          <ul className={styles.artifactList}>
            {metrics.artifacts.map((artifact) => (
              <li key={artifact.path}>
                <Heading as="span" level="subsection">{artifact.name}</Heading>
                <Text tone="muted">{artifact.path}</Text>
                {artifact.size !== undefined && <Text tone="muted">{artifact.size} bytes</Text>}
              </li>
            ))}
          </ul>
        ) : (
          <Text tone="muted">No artefacts exported yet.</Text>
        )}
      </PanelCard>
    </div>
  );
}

export default ObservabilityCenter;
