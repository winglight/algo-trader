import { useCallback, useEffect, useMemo, useState } from 'react';
import { PanelCard, Heading, Text } from '@ui-kit';
import { newsClient } from '../../../../services/api/client';
import type {
  CreatedTrainingJob,
  NewsItem,
  NewsOverviewResponse,
  NewsQueryResponse,
  TrainJobResponse
} from '../types';
import styles from './DatasetManager.module.css';

interface DatasetManagerProps {
  onJobCreated: (job: CreatedTrainingJob) => void;
  onDataMutated: () => Promise<void> | void;
  overview: NewsOverviewResponse | null;
}

type LabelValue = 'bullish' | 'neutral' | 'bearish';

interface ParsedSeedItem {
  source: string;
  title: string;
  summary: string;
  symbols: string[];
  sentiment: number;
  published_at: string;
}

const DEMO_SEED_ITEMS: ParsedSeedItem[] = [
  {
    source: 'GlobalWire',
    title: 'Central bank hints at gradual rate cuts as inflation cools',
    summary:
      'Monetary policy officials signalled a shift toward accommodative policy citing persistent disinflation across core components.',
    symbols: ['DXY', 'SPX'],
    sentiment: 0.28,
    published_at: new Date(Date.now() - 1000 * 60 * 60 * 3).toISOString()
  },
  {
    source: 'CryptoPulse',
    title: 'Layer-2 adoption accelerates as major exchange integrates rollups',
    summary:
      'Exchange liquidity providers now settle trades on optimistic rollups, reducing withdrawal latency for retail accounts.',
    symbols: ['ETH', 'OP'],
    sentiment: 0.55,
    published_at: new Date(Date.now() - 1000 * 60 * 60 * 6).toISOString()
  },
  {
    source: 'CommoditiesDaily',
    title: 'Oil demand outlook trimmed amid manufacturing contraction',
    summary:
      'Global PMI readings slipped to multi-year lows, prompting energy analysts to revise demand forecasts lower.',
    symbols: ['CL', 'XLE'],
    sentiment: -0.34,
    published_at: new Date(Date.now() - 1000 * 60 * 60 * 9).toISOString()
  }
];

function parseCsvValue(value: string) {
  const trimmed = value.trim();
  if (trimmed.startsWith('"') && trimmed.endsWith('"')) {
    return trimmed.slice(1, -1).replace(/""/g, '"');
  }
  return trimmed;
}

function splitCsvLine(line: string) {
  const values: string[] = [];
  let current = '';
  let inQuotes = false;

  for (let i = 0; i < line.length; i += 1) {
    const char = line[i];
    if (char === '"') {
      if (inQuotes && line[i + 1] === '"') {
        current += '"';
        i += 1;
      } else {
        inQuotes = !inQuotes;
      }
    } else if (char === ',' && !inQuotes) {
      values.push(parseCsvValue(current));
      current = '';
    } else {
      current += char;
    }
  }
  values.push(parseCsvValue(current));
  return values;
}

function parseCsv(text: string): ParsedSeedItem[] {
  const lines = text
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter((line) => line.length > 0);
  if (lines.length <= 1) {
    return [];
  }
  const header = splitCsvLine(lines[0]).map((entry) => entry.toLowerCase());
  const requiredColumns = ['source', 'title', 'summary', 'symbols', 'sentiment', 'published_at'];
  const missing = requiredColumns.filter((column) => !header.includes(column));
  if (missing.length) {
    throw new Error(`Missing required columns: ${missing.join(', ')}`);
  }
  const indices = Object.fromEntries(header.map((name, index) => [name, index]));

  return lines.slice(1).map((line) => {
    const cells = splitCsvLine(line);
    const sentimentRaw = cells[indices.sentiment] ?? '0';
    const sentiment = Number.parseFloat(sentimentRaw);
    const symbolRaw = cells[indices.symbols] ?? '';
    const symbolTokens = symbolRaw
      .split(/[|;,]/)
      .map((token) => token.trim().toUpperCase())
      .filter(Boolean);
    const publishedAt = cells[indices.published_at] ?? new Date().toISOString();

    return {
      source: cells[indices.source] ?? 'unknown',
      title: cells[indices.title] ?? 'Untitled headline',
      summary: cells[indices.summary] ?? '',
      symbols: symbolTokens,
      sentiment: Number.isFinite(sentiment) ? sentiment : 0,
      published_at: new Date(publishedAt).toISOString()
    } satisfies ParsedSeedItem;
  });
}

function formatDate(input: string) {
  const parsed = new Date(input);
  if (Number.isNaN(parsed.getTime())) {
    return input;
  }
  return parsed.toLocaleString();
}

const LABELS: { value: LabelValue; label: string }[] = [
  { value: 'bullish', label: 'Bullish' },
  { value: 'neutral', label: 'Neutral' },
  { value: 'bearish', label: 'Bearish' }
];

function DatasetManager({ onJobCreated, onDataMutated, overview }: DatasetManagerProps) {
  const [symbolFilter, setSymbolFilter] = useState('');
  const [limit, setLimit] = useState(20);
  const [newsItems, setNewsItems] = useState<NewsItem[]>([]);
  const [isLoading, setIsLoading] = useState(false);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [seedMessage, setSeedMessage] = useState<string | null>(null);
  const [clearExisting, setClearExisting] = useState(false);
  const [csvFile, setCsvFile] = useState<File | null>(null);
  const [uploadMessage, setUploadMessage] = useState<string | null>(null);
  const [isUploading, setIsUploading] = useState(false);
  const [labels, setLabels] = useState<Record<string, LabelValue>>({});
  const [routingMessage, setRoutingMessage] = useState<string | null>(null);
  const [routing, setRouting] = useState(false);

  const loadNews = useCallback(
    async (nextSymbol?: string, nextLimit?: number) => {
      setIsLoading(true);
      setErrorMessage(null);
      try {
        const response = await newsClient.get<NewsQueryResponse>('news', {
          query: {
            limit: (nextLimit ?? limit).toString(),
            symbol: (nextSymbol ?? symbolFilter) || undefined
          }
        });
        setNewsItems(response.items ?? []);
        setLabels({});
      } catch (error) {
        console.warn('Failed to fetch news items', error);
        setErrorMessage('Unable to load news items. Ensure the news service API is reachable.');
      } finally {
        setIsLoading(false);
      }
    },
    [limit, symbolFilter]
  );

  useEffect(() => {
    void loadNews();
  }, [loadNews]);

  const activeSymbols = useMemo(() => overview?.symbol_heat.map((entry) => entry.symbol) ?? [], [overview]);

  async function handleSeedDemo() {
    setSeedMessage('Sending demo payload to the ingestion service…');
    try {
      await newsClient.post('news/demo/seed', {
        clear_existing: clearExisting,
        items: DEMO_SEED_ITEMS
      });
      setSeedMessage('Demo dataset seeded successfully.');
      await loadNews();
      await onDataMutated();
    } catch (error) {
      console.error('Failed to seed demo data', error);
      setSeedMessage('Seeding failed. Review the service logs for additional details.');
    }
  }

  async function handleUploadSubmit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!csvFile) {
      setUploadMessage('Select a CSV file containing labeled news items.');
      return;
    }
    setIsUploading(true);
    setUploadMessage('Parsing CSV and forwarding to the ingestion endpoint…');
    try {
      const text = await csvFile.text();
      const parsed = parseCsv(text);
      if (!parsed.length) {
        setUploadMessage('No rows detected in the CSV file.');
        setIsUploading(false);
        return;
      }
      await newsClient.post('news/demo/seed', {
        clear_existing: false,
        items: parsed
      });
      setUploadMessage(`Uploaded ${parsed.length} rows for ingestion.`);
      setCsvFile(null);
      const csvInput = event.currentTarget.elements.namedItem('csv') as HTMLInputElement | null;
      if (csvInput) {
        csvInput.value = '';
      }
      await loadNews();
      await onDataMutated();
    } catch (error) {
      console.error('Failed to upload CSV records', error);
      setUploadMessage('CSV upload failed. Ensure the header contains source,title,summary,symbols,sentiment,published_at.');
    } finally {
      setIsUploading(false);
    }
  }

  async function handleRouteToTraining() {
    const staged = newsItems.filter((item) => labels[item.id]);
    if (!staged.length) {
      setRoutingMessage('Label at least one news item before routing to training.');
      return;
    }

    const counts: Record<LabelValue, number> = {
      bullish: 0,
      neutral: 0,
      bearish: 0
    };

    staged.forEach((item) => {
      const label = labels[item.id];
      counts[label] += 1;
    });

    const datasetName = `manual-labels-${symbolFilter || 'global'}-${Date.now()}`;
    const hyperparameters: Record<string, unknown> = {
      label_counts: counts,
      sample_size: staged.length
    };

    if (symbolFilter) {
      hyperparameters.symbol = symbolFilter.toUpperCase();
    }

    setRouting(true);
    setRoutingMessage('Submitting training job with labeled payload…');
    try {
      const response = await newsClient.post<TrainJobResponse>('train_jobs', {
        dataset: datasetName,
        notes: `Manual labels routed from dashboard (${symbolFilter || 'all symbols'})`,
        hyperparameters
      });
      onJobCreated({
        id: response.job_id,
        dataset: datasetName,
        notes: `Manual labels (${symbolFilter || 'all symbols'})`,
        hyperparameters,
        source: 'labeling-workbench'
      });
      setRoutingMessage(`Routed ${staged.length} labeled items into the training pipeline.`);
      setLabels({});
      await onDataMutated();
    } catch (error) {
      console.error('Failed to submit training job from labels', error);
      setRoutingMessage('Routing failed. Retry once the news service is available.');
    } finally {
      setRouting(false);
    }
  }

  return (
    <div className={styles.wrapper}>
      <PanelCard
        title="Dataset ingestion"
        footer={
          seedMessage ? (
            <Text tone="muted" role="status">
              {seedMessage}
            </Text>
          ) : null
        }
      >
        <div className={styles.seedControls}>
          <label className={styles.checkboxLabel}>
            <input
              type="checkbox"
              checked={clearExisting}
              onChange={(event) => setClearExisting(event.target.checked)}
            />
            <span>Clear existing records before seeding</span>
          </label>
          <button type="button" className={styles.primaryButton} onClick={handleSeedDemo}>
            Seed demo headlines
          </button>
        </div>
        <form className={styles.uploadForm} onSubmit={handleUploadSubmit}>
          <label className={styles.fileLabel}>
            Upload labeled CSV
            <input
              name="csv"
              type="file"
              accept=".csv"
              onChange={(event) => setCsvFile(event.target.files?.[0] ?? null)}
            />
          </label>
          <button type="submit" className={styles.secondaryButton} disabled={isUploading}>
            {isUploading ? 'Uploading…' : 'Forward to ingestor'}
          </button>
        </form>
        {uploadMessage ? <Text tone="muted">{uploadMessage}</Text> : null}
        <Text tone="muted" className={styles.hint}>
          Include the columns <code>source,title,summary,symbols,sentiment,published_at</code> in the CSV.
        </Text>
      </PanelCard>
      <PanelCard
        title="Labeling workbench"
        footer={
          routingMessage ? (
            <Text tone="muted" role="status">
              {routingMessage}
            </Text>
          ) : null
        }
      >
        <form
          className={styles.filterRow}
          onSubmit={(event) => {
            event.preventDefault();
            void loadNews(symbolFilter, limit);
          }}
        >
          <label className={styles.inlineField}>
            Symbol filter
            <input
              value={symbolFilter}
              onChange={(event) => setSymbolFilter(event.target.value)}
              placeholder="e.g. BTC"
              list="news-symbol-hints"
            />
            {activeSymbols.length ? (
              <datalist id="news-symbol-hints">
                {activeSymbols.map((symbol) => (
                  <option key={symbol} value={symbol} />
                ))}
              </datalist>
            ) : null}
          </label>
          <label className={styles.inlineField}>
            Limit
            <input
              type="number"
              value={limit}
              min={1}
              max={100}
              onChange={(event) => setLimit(Number.parseInt(event.target.value, 10) || 20)}
            />
          </label>
          <button type="submit" className={styles.secondaryButton} disabled={isLoading}>
            {isLoading ? 'Loading…' : 'Refresh'}
          </button>
        </form>
        {errorMessage ? <Text className={styles.error}>{errorMessage}</Text> : null}
        <div className={styles.tableContainer}>
          <table className={styles.newsTable}>
            <thead>
              <tr>
                <th>Headline</th>
                <th>Source</th>
                <th>Sentiment</th>
                <th>Published</th>
                <th>Symbols</th>
                <th>Label</th>
              </tr>
            </thead>
            <tbody>
              {newsItems.length === 0 ? (
                <tr>
                  <td colSpan={6}>
                    <Text tone="muted">No news items matched the current filters.</Text>
                  </td>
                </tr>
              ) : (
                newsItems.map((item) => (
                  <tr key={item.id}>
                    <td>
                      <Heading as="h4" level="caption" className={styles.headline}>
                        {item.title}
                      </Heading>
                      <Text tone="muted" className={styles.summary}>
                        {item.summary}
                      </Text>
                    </td>
                    <td>{item.source}</td>
                    <td>
                      <span
                        className={styles.sentimentBadge}
                        data-tone={item.sentiment > 0.1 ? 'positive' : item.sentiment < -0.1 ? 'negative' : 'neutral'}
                      >
                        {item.sentiment.toFixed(2)}
                      </span>
                    </td>
                    <td>{formatDate(item.published_at)}</td>
                    <td>
                      <ul className={styles.symbolList}>
                        {item.symbols.map((symbol) => (
                          <li key={symbol}>{symbol}</li>
                        ))}
                      </ul>
                    </td>
                    <td>
                      <select
                        value={labels[item.id] ?? ''}
                        onChange={(event) =>
                          setLabels((current) => ({
                            ...current,
                            [item.id]: event.target.value as LabelValue
                          }))
                        }
                      >
                        <option value="">Label…</option>
                        {LABELS.map((entry) => (
                          <option key={entry.value} value={entry.value}>
                            {entry.label}
                          </option>
                        ))}
                      </select>
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
        <div className={styles.actionsRow}>
          <button
            type="button"
            className={styles.primaryButton}
            onClick={handleRouteToTraining}
            disabled={routing}
          >
            {routing ? 'Submitting…' : 'Route labeled items to training'}
          </button>
        </div>
      </PanelCard>
    </div>
  );
}

export default DatasetManager;
