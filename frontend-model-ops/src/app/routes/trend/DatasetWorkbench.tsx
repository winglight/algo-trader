import { useCallback, useEffect, useMemo, useState } from 'react';
import { PanelCard, Heading, Text } from '@ui-kit';
import clsx from 'clsx';
import { modelOpsClient } from '../../../services/api/client';
import styles from './DatasetWorkbench.module.css';

interface CachedSplit {
  id: string;
  symbol: string;
  interval: string;
  lookbackWindow: string;
  createdAt: string;
  rows: number;
  featureCount: number;
  startAt?: string;
  endAt?: string;
  features?: string[];
}

interface FeatureStatistic {
  feature: string;
  mean: number;
  std: number;
  min: number;
  max: number;
  missingRatio?: number;
}

interface CachedSplitResponse {
  splits: CachedSplit[];
  syntheticEnabled?: boolean;
  defaults?: DatasetDefaults;
}

interface FeaturePreviewResponse {
  statistics: FeatureStatistic[];
  warnings?: string[];
}

interface DatasetDefaults {
  cachePath: string;
  defaultSymbol: string;
  defaultInterval: string;
  sequenceLength: number;
}

function formatDate(input: string) {
  const date = new Date(input);
  if (Number.isNaN(date.getTime())) {
    return input;
  }
  return date.toLocaleString();
}

function DatasetWorkbench() {
  const [splits, setSplits] = useState<CachedSplit[]>([]);
  const [selectedSplit, setSelectedSplit] = useState<string>('');
  const [featurePreview, setFeaturePreview] = useState<FeatureStatistic[]>([]);
  const [featureWarnings, setFeatureWarnings] = useState<string[]>([]);
  const [syntheticEnabled, setSyntheticEnabled] = useState(false);
  const [defaults, setDefaults] = useState<DatasetDefaults | null>(null);
  const [symbolInput, setSymbolInput] = useState('');
  const [intervalInput, setIntervalInput] = useState('');
  const [lookbackInput, setLookbackInput] = useState('');
  const [isGenerating, setIsGenerating] = useState(false);
  const [generationMessage, setGenerationMessage] = useState<string | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  const loadSplits = useCallback(async () => {
    try {
      const response = await modelOpsClient.get<CachedSplitResponse>('datasets/splits');
      const fetchedSplits = response.splits ?? [];
      setSplits(fetchedSplits);
      if (typeof response.syntheticEnabled === 'boolean') {
        setSyntheticEnabled(response.syntheticEnabled);
      }
      setDefaults(response.defaults ?? null);
      if (!selectedSplit && fetchedSplits.length > 0) {
        setSelectedSplit(fetchedSplits[0].id);
      } else if (selectedSplit && !fetchedSplits.some((split) => split.id === selectedSplit)) {
        setSelectedSplit(fetchedSplits[0]?.id ?? '');
      }
      setErrorMessage(null);
    } catch (error) {
      console.warn('Failed to fetch cached splits', error);
      setErrorMessage('Unable to load cached dataset splits. Connect to the model ops API.');
      setSplits([]);
    }
  }, [selectedSplit]);

  useEffect(() => {
    void loadSplits();
  }, [loadSplits]);

  useEffect(() => {
    if (!selectedSplit) {
      setFeaturePreview([]);
      setFeatureWarnings([]);
      return;
    }

    async function loadPreview() {
      try {
        const response = await modelOpsClient.get<FeaturePreviewResponse>(
          `datasets/splits/${selectedSplit}/features`
        );
        setFeaturePreview(response.statistics ?? []);
        setFeatureWarnings(response.warnings ?? []);
      } catch (error) {
        console.warn('Failed to load feature statistics', error);
        setFeaturePreview([]);
        setFeatureWarnings(['Unable to load feature statistics for this split.']);
      }
    }

    void loadPreview();
  }, [selectedSplit]);

  const selectedSplitMeta = useMemo(
    () => splits.find((split) => split.id === selectedSplit),
    [splits, selectedSplit]
  );

  useEffect(() => {
    if (selectedSplitMeta) {
      setSymbolInput(selectedSplitMeta.symbol);
      setIntervalInput(selectedSplitMeta.interval);
      setLookbackInput(String(selectedSplitMeta.rows));
    } else if (defaults) {
      setSymbolInput(defaults.defaultSymbol);
      setIntervalInput(defaults.defaultInterval);
      setLookbackInput(String(defaults.sequenceLength));
    }
  }, [selectedSplitMeta, defaults]);

  async function handleSyntheticToggle(event: React.ChangeEvent<HTMLInputElement>) {
    const next = event.target.checked;
    setSyntheticEnabled(next);
    try {
      await modelOpsClient.post('datasets/synthetic', { enabled: next });
    } catch (error) {
      console.warn('Failed to toggle synthetic dataset generation', error);
      setSyntheticEnabled(!next);
    }
  }

  async function handleGenerate(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const lookback = Number.parseInt(lookbackInput, 10);
    if (!Number.isFinite(lookback) || lookback <= 0) {
      setGenerationMessage('Enter a positive lookback window.');
      return;
    }

    const payload = {
      symbol: symbolInput.trim(),
      interval: intervalInput.trim(),
      lookback,
      split: selectedSplit || 'train'
    };

    if (!payload.symbol || !payload.interval) {
      setGenerationMessage('Symbol and interval are required.');
      return;
    }

    setIsGenerating(true);
    setGenerationMessage(null);
    try {
      const response = await modelOpsClient.post<CachedSplit>('datasets/splits', payload);
      setGenerationMessage('Dataset split generated from cached market data.');
      setSelectedSplit(response.id);
      setLookbackInput(String(lookback));
      await loadSplits();
    } catch (error) {
      console.error('Failed to generate dataset split from cache', error);
      setGenerationMessage('Unable to generate dataset from local cache. Verify market data availability.');
    } finally {
      setIsGenerating(false);
    }
  }

  return (
    <div className={styles.grid}>
      <PanelCard title="Cached dataset splits">
        {errorMessage ? (
          <Text className={styles.error}>{errorMessage}</Text>
        ) : (
            <div className={styles.splitList}>
              {splits.length === 0 ? (
                <Text tone="muted">No cached splits yet. Generate a split from local cache to begin.</Text>
              ) : (
              splits.map((split) => (
                <button
                  key={split.id}
                  type="button"
                  className={clsx(styles.splitButton, split.id === selectedSplit && styles.activeSplit)}
                  onClick={() => setSelectedSplit(split.id)}
                >
                  <Heading as="h3" level="subsection">{split.symbol}</Heading>
                  <Text tone="muted">
                    {split.lookbackWindow} • {split.rows.toLocaleString()} rows • {split.featureCount}{' '}
                    features
                  </Text>
                  <Text tone="muted">Cached {formatDate(split.createdAt)}</Text>
                </button>
              ))
            )}
          </div>
        )}
      </PanelCard>
      <PanelCard title="Dataset preparation">
        <form className={styles.generatorForm} onSubmit={handleGenerate}>
          <div className={styles.formRow}>
            <label className={styles.label} htmlFor="dataset-symbol">
              Symbol
            </label>
            <input
              id="dataset-symbol"
              value={symbolInput}
              onChange={(event) => setSymbolInput(event.target.value)}
              placeholder="e.g. BTC-USDT"
              className={styles.input}
            />
          </div>
          <div className={styles.inlineFields}>
            <div className={styles.formRow}>
              <label className={styles.label} htmlFor="dataset-interval">
                Interval
              </label>
              <input
                id="dataset-interval"
                value={intervalInput}
                onChange={(event) => setIntervalInput(event.target.value)}
                placeholder="e.g. 1h"
                className={styles.input}
              />
            </div>
            <div className={styles.formRow}>
              <label className={styles.label} htmlFor="dataset-lookback">
                Lookback (rows)
              </label>
              <input
                id="dataset-lookback"
                value={lookbackInput}
                onChange={(event) => setLookbackInput(event.target.value)}
                type="number"
                min={1}
                className={styles.input}
              />
            </div>
          </div>
          <button type="submit" className={styles.primaryButton} disabled={isGenerating}>
            {isGenerating ? 'Generating…' : 'Generate from local cache'}
          </button>
          {generationMessage && <Text className={styles.statusText}>{generationMessage}</Text>}
        </form>
        <label className={styles.toggleRow}>
          <input type="checkbox" checked={syntheticEnabled} onChange={handleSyntheticToggle} />
          <span>Enable synthetic gap-filling rows</span>
        </label>
        <Text tone="muted">
          Synthetic rows are generated when cached splits contain missing periods. Disable to rely on
          raw data only.
        </Text>
      </PanelCard>
      <PanelCard title="Feature statistics preview">
        {selectedSplitMeta ? (
          <div className={styles.previewHeader}>
            <Heading as="h3" level="subsection">
              {selectedSplitMeta.symbol} – {selectedSplitMeta.lookbackWindow}
            </Heading>
            <Text tone="muted">{selectedSplitMeta.rows.toLocaleString()} rows analysed</Text>
          </div>
        ) : (
          <Text tone="muted">Select a cached split to preview engineered features.</Text>
        )}
        {featureWarnings.length > 0 && (
          <ul className={styles.warningList}>
            {featureWarnings.map((warning) => (
              <li key={warning}>{warning}</li>
            ))}
          </ul>
        )}
        <div className={styles.tableWrapper}>
          <table className={styles.table}>
            <thead>
              <tr>
                <th>Feature</th>
                <th>Mean</th>
                <th>Std</th>
                <th>Min</th>
                <th>Max</th>
                <th>Missing</th>
              </tr>
            </thead>
            <tbody>
              {featurePreview.length === 0 ? (
                <tr>
                  <td colSpan={6}>
                    <Text tone="muted">Feature statistics will appear when a split is selected.</Text>
                  </td>
                </tr>
              ) : (
                featurePreview.map((stat) => (
                  <tr key={stat.feature}>
                    <td>{stat.feature}</td>
                    <td>{stat.mean.toFixed(4)}</td>
                    <td>{stat.std.toFixed(4)}</td>
                    <td>{stat.min.toFixed(4)}</td>
                    <td>{stat.max.toFixed(4)}</td>
                    <td>{stat.missingRatio !== undefined ? `${(stat.missingRatio * 100).toFixed(1)}%` : '—'}</td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      </PanelCard>
    </div>
  );
}

export default DatasetWorkbench;
