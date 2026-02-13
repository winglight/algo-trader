import { useEffect, useMemo, useState } from 'react';
import { PanelCard, Heading, Text } from '@ui-kit';
import { newsClient } from '../../../../services/api/client';
import type {
  NewsOverviewResponse,
  PredictionResponse,
  PredictionSignal,
  RecentSignalsResponse
} from '../types';
import styles from './InferencePlayground.module.css';

interface InferencePlaygroundProps {
  overview: NewsOverviewResponse | null;
  onRefreshOverview: () => Promise<void> | void;
}

function sentimentTone(value: number) {
  if (value > 0.1) {
    return 'positive';
  }
  if (value < -0.1) {
    return 'negative';
  }
  return 'neutral';
}

function formatDate(input: string) {
  const parsed = new Date(input);
  if (Number.isNaN(parsed.getTime())) {
    return input;
  }
  return parsed.toLocaleString();
}

function InferencePlayground({ overview, onRefreshOverview }: InferencePlaygroundProps) {
  const [headline, setHeadline] = useState('');
  const [symbols, setSymbols] = useState('');
  const [modelVersion, setModelVersion] = useState('');
  const [publishSignals, setPublishSignals] = useState(false);
  const [prediction, setPrediction] = useState<PredictionSignal[] | null>(null);
  const [predictionInfo, setPredictionInfo] = useState<string | null>(null);
  const [isPredicting, setIsPredicting] = useState(false);
  const [recentSignals, setRecentSignals] = useState<PredictionSignal[]>([]);
  const [signalsMessage, setSignalsMessage] = useState<string | null>(null);

  const heatEntries = useMemo(() => overview?.symbol_heat ?? [], [overview]);
  const headlineLeaders = overview?.top_headlines ?? [];
  const overviewSignals = overview?.recent_signals ?? [];

  const maxArticles = useMemo(
    () => heatEntries.reduce((max, entry) => Math.max(max, entry.articles), 0),
    [heatEntries]
  );

  async function loadSignals(limit = 8) {
    try {
      const response = await newsClient.get<RecentSignalsResponse>('news/signals', {
        query: { limit: limit.toString() }
      });
      setRecentSignals(response.signals ?? []);
      setSignalsMessage(`Loaded ${response.signals?.length ?? 0} cached signals.`);
    } catch (error) {
      console.error('Failed to fetch recent signals', error);
      setSignalsMessage('Unable to load cached signals.');
    }
  }

  useEffect(() => {
    void loadSignals();
  }, []);

  async function handlePredict(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!headline.trim()) {
      setPredictionInfo('Enter headline text before requesting a prediction.');
      return;
    }
    setIsPredicting(true);
    setPredictionInfo('Calling /news-service/news/predict…');

    const symbolList = symbols
      .split(',')
      .map((token) => token.trim())
      .filter(Boolean);

    try {
      const response = await newsClient.post<PredictionResponse>('news/predict', {
        items: [
          {
            id: `playground-${Date.now()}`,
            text: headline,
            symbols: symbolList,
            published_at: new Date().toISOString()
          }
        ],
        model_version: modelVersion || undefined,
        publish: publishSignals
      });
      setPrediction(response.signals ?? []);
      setPredictionInfo(`Predictions evaluated with model ${response.model_version}.`);
      setHeadline('');
      setSymbols('');
      await onRefreshOverview();
      await loadSignals();
    } catch (error) {
      console.error('Prediction request failed', error);
      setPredictionInfo('Prediction failed. Review the logs for details.');
    } finally {
      setIsPredicting(false);
    }
  }

  return (
    <PanelCard
      title="Inference playground"
      footer={predictionInfo ? <Text tone="muted">{predictionInfo}</Text> : undefined}
    >
      <form className={styles.form} onSubmit={handlePredict}>
        <Heading as="h4" level="subsection">
          Validate a headline
        </Heading>
        <label className={styles.field}>
          Headline text
          <textarea
            value={headline}
            onChange={(event) => setHeadline(event.target.value)}
            placeholder="Stablecoin issuer announces new reserve attestations"
            required
          />
        </label>
        <label className={styles.field}>
          Symbols (comma separated)
          <input
            value={symbols}
            onChange={(event) => setSymbols(event.target.value)}
            placeholder="BTC,ETH"
          />
        </label>
        <label className={styles.field}>
          Model override (optional)
          <input
            value={modelVersion}
            onChange={(event) => setModelVersion(event.target.value)}
            placeholder="news-v2"
          />
        </label>
        <label className={styles.checkboxRow}>
          <input
            type="checkbox"
            checked={publishSignals}
            onChange={(event) => setPublishSignals(event.target.checked)}
          />
          <span>Publish signals to the streaming channel</span>
        </label>
        <button type="submit" className={styles.primaryButton} disabled={isPredicting}>
          {isPredicting ? 'Predicting…' : 'Run prediction'}
        </button>
      </form>
      <div className={styles.predictionResults}>
        <Heading as="h4" level="subsection">
          Latest playground signals
        </Heading>
        {prediction && prediction.length ? (
          <ul className={styles.signalList}>
            {prediction.map((signal) => (
              <li key={signal.id}>
                <div className={styles.signalHeader}>
                  <Heading as="h5" level="caption">
                    {signal.model_version} • {signal.rating}
                  </Heading>
                  <span className={styles.signalProbability}>{signal.probability.toFixed(3)}</span>
                </div>
                <Text>{signal.text}</Text>
                <Text tone="muted">{signal.symbols.join(', ')}</Text>
              </li>
            ))}
          </ul>
        ) : (
          <Text tone="muted">Run the playground to populate preview signals.</Text>
        )}
      </div>
      <div className={styles.sectionGrid}>
        <section>
          <Heading as="h4" level="subsection">
            Symbol heatmap
          </Heading>
          {heatEntries.length === 0 ? (
            <Text tone="muted">No ingested news yet.</Text>
          ) : (
            <ul className={styles.heatmap}>
              {heatEntries.map((entry) => (
                <li key={entry.symbol}>
                  <div className={styles.heatRow}>
                    <span className={styles.symbol}>{entry.symbol}</span>
                    <div className={styles.barWrapper}>
                      <div
                        className={styles.bar}
                        style={{ width: `${maxArticles ? (entry.articles / maxArticles) * 100 : 0}%` }}
                        data-tone={sentimentTone(entry.avg_sentiment)}
                      />
                    </div>
                    <span className={styles.value}>{entry.articles} articles</span>
                  </div>
                  <Text tone="muted">Avg sentiment {entry.avg_sentiment.toFixed(2)}</Text>
                </li>
              ))}
            </ul>
          )}
        </section>
        <section>
          <Heading as="h4" level="subsection">
            Headline leaderboard
          </Heading>
          {headlineLeaders.length === 0 ? (
            <Text tone="muted">Ingest articles to populate the leaderboard.</Text>
          ) : (
            <ol className={styles.leaderboard}>
              {headlineLeaders.map((headlineEntry, index) => (
                <li key={headlineEntry.id}>
                  <div className={styles.leaderHeader}>
                    <span className={styles.rank}>#{index + 1}</span>
                    <Heading as="h5" level="caption">
                      {headlineEntry.title}
                    </Heading>
                  </div>
                  <Text tone="muted">
                    {headlineEntry.source} • {formatDate(headlineEntry.published_at)}
                  </Text>
                  <Text tone="muted">Sentiment {headlineEntry.sentiment.toFixed(2)}</Text>
                </li>
              ))}
            </ol>
          )}
        </section>
      </div>
      <div className={styles.sectionGrid}>
        <section>
          <Heading as="h4" level="subsection">
            Cached sentiment signals
          </Heading>
          <button type="button" className={styles.refreshButton} onClick={() => void loadSignals()}>
            Refresh
          </button>
          {signalsMessage ? <Text tone="muted">{signalsMessage}</Text> : null}
          {recentSignals.length === 0 ? (
            <Text tone="muted">No cached signals exposed by /news-service/news/signals.</Text>
          ) : (
            <ul className={styles.signalList}>
              {recentSignals.map((signal) => (
                <li key={signal.id}>
                  <div className={styles.signalHeader}>
                    <Heading as="h5" level="caption">
                      {signal.model_version}
                    </Heading>
                    <span className={styles.signalProbability}>{signal.probability.toFixed(3)}</span>
                  </div>
                  <Text>{signal.text}</Text>
                  <Text tone="muted">{signal.symbols.join(', ')}</Text>
                  <Text tone="muted">{formatDate(signal.created_at)}</Text>
                </li>
              ))}
            </ul>
          )}
        </section>
        <section>
          <Heading as="h4" level="subsection">
            Overview recent signals
          </Heading>
          {overviewSignals.length === 0 ? (
            <Text tone="muted">Overview has not recorded sentiment signals yet.</Text>
          ) : (
            <ul className={styles.signalList}>
              {overviewSignals.map((signal) => (
                <li key={signal.id}>
                  <div className={styles.signalHeader}>
                    <Heading as="h5" level="caption">
                      {signal.model_version}
                    </Heading>
                    <span className={styles.signalProbability}>{signal.probability.toFixed(3)}</span>
                  </div>
                  <Text tone="muted">Rating {signal.rating}</Text>
                  <Text tone="muted">{signal.symbols.join(', ')}</Text>
                  <Text tone="muted">{formatDate(signal.created_at)}</Text>
                </li>
              ))}
            </ul>
          )}
        </section>
      </div>
    </PanelCard>
  );
}

export default InferencePlayground;
