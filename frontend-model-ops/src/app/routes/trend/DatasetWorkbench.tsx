import { useEffect, useMemo, useState } from 'react';
import { PanelCard, Heading, Text } from '@ui-kit';
import clsx from 'clsx';
import { modelOpsClient } from '../../../services/api/client';
import styles from './DatasetWorkbench.module.css';

interface CachedSplit {
  id: string;
  symbol: string;
  lookbackWindow: string;
  createdAt: string;
  rows: number;
  featureCount: number;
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
}

interface FeaturePreviewResponse {
  statistics: FeatureStatistic[];
  warnings?: string[];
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
  const [isUploading, setIsUploading] = useState(false);
  const [uploadResult, setUploadResult] = useState<string | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  useEffect(() => {
    async function loadSplits() {
      try {
        const response = await modelOpsClient.get<CachedSplitResponse>('datasets/splits');
        setSplits(response.splits ?? []);
        if (typeof response.syntheticEnabled === 'boolean') {
          setSyntheticEnabled(response.syntheticEnabled);
        }
        if (!selectedSplit && response.splits?.length) {
          setSelectedSplit(response.splits[0].id);
        }
      } catch (error) {
        console.warn('Failed to fetch cached splits', error);
        setErrorMessage('Unable to load cached dataset splits. Connect to the model ops API.');
      }
    }

    void loadSplits();
  }, [selectedSplit]);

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

  async function handleUpload(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const fileInput = form.elements.namedItem('candles') as HTMLInputElement | null;
    const symbolInput = form.elements.namedItem('symbol') as HTMLInputElement | null;

    if (!fileInput?.files?.length) {
      setUploadResult('Select a CSV or Parquet file to upload.');
      return;
    }

    const formData = new FormData();
    formData.append('file', fileInput.files[0]);
    if (symbolInput?.value) {
      formData.append('symbol', symbolInput.value);
    }

    setIsUploading(true);
    setUploadResult(null);
    setErrorMessage(null);

    try {
      await modelOpsClient.post('datasets/raw-candles', formData);
      setUploadResult('Upload scheduled. The dataset manager will index candles shortly.');
      form.reset();
      const response = await modelOpsClient.get<CachedSplitResponse>('datasets/splits');
      setSplits(response.splits ?? []);
    } catch (error) {
      console.error('Failed to upload candles', error);
      setUploadResult('Failed to upload raw candles. Check API connectivity.');
    } finally {
      setIsUploading(false);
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
              <Text tone="muted">No cached splits yet. Upload raw candles to generate splits.</Text>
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
      <PanelCard title="Raw candle ingestion">
        <form className={styles.uploadForm} onSubmit={handleUpload}>
          <label className={styles.label}>
            Symbol
            <input name="symbol" placeholder="e.g. BTC-USDT" className={styles.input} />
          </label>
          <label className={styles.label}>
            Candle file
            <input name="candles" type="file" accept=".csv,.parquet" className={styles.input} />
          </label>
          <button type="submit" className={styles.primaryButton} disabled={isUploading}>
            {isUploading ? 'Uploading…' : 'Upload raw candles'}
          </button>
          {uploadResult && <Text tone="muted">{uploadResult}</Text>}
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
