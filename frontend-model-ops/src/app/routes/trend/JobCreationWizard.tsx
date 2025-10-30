import { useEffect, useMemo, useState } from 'react';
import { PanelCard, Heading, Text } from '@ui-kit';
import clsx from 'clsx';
import { Link } from 'react-router-dom';
import { modelOpsClient } from '../../../services/api/client';
import { useAppSelector } from '../../../store/hooks';
import styles from './JobCreationWizard.module.css';
import { RESOURCE_TEMPLATES_UPDATED_EVENT } from './templateEvents';

type JobType = 'train' | 'optimize';

interface FusionDefaults {
  horizon: string;
  lookback: string;
  fusionStrategy: string;
  window: string;
}

interface ResourceTemplate {
  id: string;
  name: string;
  description?: string;
  resources: {
    cpu: number;
    memoryGb: number;
    gpu?: number;
  };
}

interface SyntheticControls {
  maxRows: number;
  noiseLevel: number;
  seasonalResample?: string;
}

interface TemplateResponse {
  templates: ResourceTemplate[];
}

interface DefaultsResponse {
  defaults: FusionDefaults;
  synthetic: SyntheticControls;
}

interface CachedDatasetSplit {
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

interface CachedDatasetSplitResponse {
  splits: CachedDatasetSplit[];
}

const FAVORITES_KEY = 'modelOps.favoriteResourceTemplates';

function humanizeModelName(name: string) {
  if (!name) {
    return 'Trend model';
  }
  return name
    .split(/[_\-\s]+/)
    .filter(Boolean)
    .map((segment) => segment.charAt(0).toUpperCase() + segment.slice(1))
    .join(' ');
}

function formatDatasetLabel(split: CachedDatasetSplit) {
  return `${split.symbol} • ${split.interval} • ${split.lookbackWindow}`;
}

function JobCreationWizard() {
  const registryEntries = useAppSelector((state) => state.registry.entries);
  const [jobType, setJobType] = useState<JobType>('train');
  const [name, setName] = useState('');
  const [datasetId, setDatasetId] = useState('');
  const [datasetSplits, setDatasetSplits] = useState<CachedDatasetSplit[]>([]);
  const [templates, setTemplates] = useState<ResourceTemplate[]>([]);
  const [templateRefreshKey, setTemplateRefreshKey] = useState(0);
  const [defaults, setDefaults] = useState<FusionDefaults | null>(null);
  const [syntheticControls, setSyntheticControls] = useState<SyntheticControls | null>(null);
  const [selectedTemplateId, setSelectedTemplateId] = useState('');
  const [useSyntheticRows, setUseSyntheticRows] = useState(true);
  const [syntheticRowLimit, setSyntheticRowLimit] = useState(0);
  const [syntheticNoise, setSyntheticNoise] = useState(0);
  const [favoriteTemplateIds, setFavoriteTemplateIds] = useState<string[]>([]);
  const [submitting, setSubmitting] = useState(false);
  const [submitMessage, setSubmitMessage] = useState<string | null>(null);
  const [isNameTouched, setIsNameTouched] = useState(false);

  useEffect(() => {
    const stored = localStorage.getItem(FAVORITES_KEY);
    if (stored) {
      try {
        setFavoriteTemplateIds(JSON.parse(stored));
      } catch (error) {
        console.warn('Failed to parse favorite templates cache', error);
      }
    }
  }, []);

  useEffect(() => {
    async function loadDatasetSplits() {
      try {
        const response = await modelOpsClient.get<CachedDatasetSplitResponse>('datasets/splits');
        const fetchedSplits = [...(response.splits ?? [])].sort((a, b) => {
          const aTime = new Date(a.createdAt).getTime();
          const bTime = new Date(b.createdAt).getTime();
          if (Number.isNaN(aTime) && Number.isNaN(bTime)) {
            return 0;
          }
          if (Number.isNaN(aTime)) {
            return 1;
          }
          if (Number.isNaN(bTime)) {
            return -1;
          }
          return bTime - aTime;
        });
        setDatasetSplits(fetchedSplits);
      } catch (error) {
        console.warn('Unable to load cached dataset splits for job wizard', error);
        setDatasetSplits([]);
      }
    }

    void loadDatasetSplits();
  }, []);

  useEffect(() => {
    if (datasetSplits.length === 0) {
      setDatasetId((current) => (current ? '' : current));
      return;
    }

    setDatasetId((current) => {
      if (current && datasetSplits.some((split) => split.id === current)) {
        return current;
      }
      return datasetSplits[0].id;
    });
  }, [datasetSplits]);

  useEffect(() => {
    async function loadDefaults() {
      try {
        const defaultsResponse = await modelOpsClient.get<DefaultsResponse>('fusion/defaults');
        setDefaults(defaultsResponse.defaults);
        setSyntheticControls(defaultsResponse.synthetic);
        if (defaultsResponse.synthetic) {
          setSyntheticRowLimit(defaultsResponse.synthetic.maxRows);
          setSyntheticNoise(defaultsResponse.synthetic.noiseLevel);
        }
      } catch (error) {
        console.warn('Unable to load job wizard defaults', error);
      }
    }

    void loadDefaults();
  }, []);

  useEffect(() => {
    async function loadTemplatesList() {
      try {
        const response = await modelOpsClient.get<TemplateResponse>('resources/templates');
        setTemplates(response.templates ?? []);
      } catch (error) {
        console.warn('Unable to load resource templates', error);
        setTemplates([]);
      }
    }

    void loadTemplatesList();
  }, [templateRefreshKey]);

  useEffect(() => {
    function handleTemplateUpdate() {
      setTemplateRefreshKey((current) => current + 1);
    }

    window.addEventListener(RESOURCE_TEMPLATES_UPDATED_EVENT, handleTemplateUpdate);
    return () => {
      window.removeEventListener(RESOURCE_TEMPLATES_UPDATED_EVENT, handleTemplateUpdate);
    };
  }, []);

  useEffect(() => {
    setSelectedTemplateId((current) => {
      if (templates.length === 0) {
        return '';
      }

      if (current && templates.some((template) => template.id === current)) {
        return current;
      }

      return templates[0].id;
    });
  }, [templates]);

  useEffect(() => {
    localStorage.setItem(FAVORITES_KEY, JSON.stringify(favoriteTemplateIds));
  }, [favoriteTemplateIds]);

  const selectedDatasetSplit = useMemo(
    () => datasetSplits.find((split) => split.id === datasetId) ?? null,
    [datasetSplits, datasetId]
  );

  const recommendedName = useMemo(() => {
    const registryName = registryEntries[0]?.name ?? 'trend_probability';
    const humanised = humanizeModelName(registryName);
    if (selectedDatasetSplit) {
      return `${humanised} • ${selectedDatasetSplit.symbol} (${selectedDatasetSplit.interval})`;
    }
    return `${humanised} job`;
  }, [registryEntries, selectedDatasetSplit]);

  useEffect(() => {
    if (!isNameTouched) {
      setName(recommendedName);
    }
  }, [isNameTouched, recommendedName]);

  const selectedTemplate = useMemo(
    () => templates.find((template) => template.id === selectedTemplateId) ?? null,
    [templates, selectedTemplateId]
  );

  function handleNameChange(event: React.ChangeEvent<HTMLInputElement>) {
    if (!isNameTouched) {
      setIsNameTouched(true);
    }
    setName(event.target.value);
  }

  async function handleSubmit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setSubmitting(true);
    setSubmitMessage(null);

    const endpoint = jobType === 'train' ? 'train_jobs' : 'optimize_jobs';

    if (!selectedTemplateId) {
      setSubmitMessage('Select a resource template before launching the job.');
      setSubmitting(false);
      return;
    }

    const datasetSplit =
      selectedDatasetSplit ?? datasetSplits.find((split) => split.id === datasetId) ?? datasetSplits[0] ?? null;

    if (!datasetSplit) {
      setSubmitMessage('Select a cached dataset split to launch a job.');
      setSubmitting(false);
      return;
    }

    if (!datasetSplit.startAt || !datasetSplit.endAt) {
      setSubmitMessage('The selected dataset split is missing start or end timestamps. Regenerate the split.');
      setSubmitting(false);
      return;
    }

    const features = datasetSplit.features ?? [];
    if (features.length === 0) {
      setSubmitMessage('The selected dataset split is missing feature metadata. Regenerate the split.');
      setSubmitting(false);
      return;
    }

    try {
      const trimmedName = name.trim();
      const resolvedDatasetId = datasetSplit.id;
      const payload: Record<string, unknown> = {
        name: trimmedName,
        datasetId: resolvedDatasetId,
        symbol: datasetSplit.symbol,
        timeframe: datasetSplit.interval,
        start_at: datasetSplit.startAt,
        end_at: datasetSplit.endAt,
        features,
        resource_template: selectedTemplateId,
        fusion: {}
      };

      if (useSyntheticRows) {
        payload.synthetic_rows = syntheticRowLimit;
      }

      await modelOpsClient.post(endpoint, payload);
      setSubmitMessage('Job submitted successfully. Track its progress from the experiments dashboard.');
      setIsNameTouched(false);
      setName('');
    } catch (error) {
      console.error('Failed to create job', error);
      setSubmitMessage('Job launch failed. Check the API logs for additional context.');
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div className={styles.wrapper}>
      <PanelCard title="Job type">
        <div className={styles.segmentedControl} role="tablist" aria-label="Job type selector">
          <button
            type="button"
            className={clsx(styles.segment, jobType === 'train' && styles.activeSegment)}
            onClick={() => setJobType('train')}
          >
            <Heading as="span" level="subsection">Train job</Heading>
            <Text tone="muted">Optimise weights using current fusion defaults</Text>
          </button>
          <button
            type="button"
            className={clsx(styles.segment, jobType === 'optimize' && styles.activeSegment)}
            onClick={() => setJobType('optimize')}
          >
            <Heading as="span" level="subsection">Optimisation sweep</Heading>
            <Text tone="muted">Scan hyper-parameters via synthetic augmentations</Text>
          </button>
        </div>
      </PanelCard>
      <PanelCard title="Configuration">
        <form className={styles.form} onSubmit={handleSubmit}>
          <label className={styles.label}>
            Display name
            <input value={name} onChange={handleNameChange} placeholder="Alpha Fusion" required />
          </label>
          <label className={styles.label}>
            Dataset ID
            <select
              value={datasetId}
              onChange={(event) => setDatasetId(event.target.value)}
              required
              disabled={datasetSplits.length === 0}
            >
              <option value="" disabled>
                {datasetSplits.length ? 'Select a cached dataset split' : 'No cached dataset splits available'}
              </option>
              {datasetSplits.map((split) => (
                <option key={split.id} value={split.id}>
                  {formatDatasetLabel(split)}
                </option>
              ))}
            </select>
          </label>
          {datasetSplits.length === 0 && (
            <Text tone="muted">Generate a dataset split in the dataset workbench to launch a job.</Text>
          )}
          {defaults && (
            <div className={styles.defaultsGrid}>
              <div>
                <Heading as="h3" level="subsection">Fusion defaults</Heading>
                <dl className={styles.definitionList}>
                  <div>
                    <dt>Lookback</dt>
                    <dd>{defaults.lookback}</dd>
                  </div>
                  <div>
                    <dt>Horizon</dt>
                    <dd>{defaults.horizon}</dd>
                  </div>
                  <div>
                    <dt>Strategy</dt>
                    <dd>{defaults.fusionStrategy}</dd>
                  </div>
                  <div>
                    <dt>Window</dt>
                    <dd>{defaults.window}</dd>
                  </div>
                </dl>
              </div>
              <div>
                <Heading as="h3" level="subsection">Synthetic row controls</Heading>
                <label className={styles.inlineLabel}>
                  <input
                    type="checkbox"
                    checked={useSyntheticRows}
                    onChange={(event) => setUseSyntheticRows(event.target.checked)}
                  />
                  Enable synthetic rows
                </label>
                <label className={styles.label}>
                  Maximum synthetic rows
                  <input
                    type="number"
                    value={syntheticRowLimit}
                    onChange={(event) => setSyntheticRowLimit(Number(event.target.value))}
                    min={0}
                    step={1}
                    max={syntheticControls?.maxRows ?? undefined}
                    disabled={!useSyntheticRows}
                  />
                </label>
                <label className={styles.label}>
                  Noise level (0–1 scale)
                  <input
                    type="number"
                    value={syntheticNoise}
                    onChange={(event) => setSyntheticNoise(Number(event.target.value))}
                    min={0}
                    max={syntheticControls ? Math.max(1, syntheticControls.noiseLevel) : 1}
                    step={0.01}
                    disabled={!useSyntheticRows}
                  />
                </label>
                <Text tone="muted">Enter a fractional value such as 0.05 for 5% noise.</Text>
                {syntheticControls?.seasonalResample && (
                  <Text tone="muted">Resampling cadence: {syntheticControls.seasonalResample}</Text>
                )}
              </div>
            </div>
          )}
          <div>
            <div className={styles.templateSectionHeader}>
              <Heading as="h3" level="subsection">Resource template</Heading>
              <Link to="/trend/templates" className={styles.manageTemplatesLink}>
                Manage templates
              </Link>
            </div>
            {templates.length > 0 ? (
              <div className={styles.templateList}>
                {templates.map((template) => {
                  const isFavourite = favoriteTemplateIds.includes(template.id);
                  const isSelected = template.id === selectedTemplateId;
                  return (
                    <button
                      key={template.id}
                    type="button"
                    className={clsx(styles.templateCard, isSelected && styles.activeTemplate)}
                    onClick={() => setSelectedTemplateId(template.id)}
                  >
                    <div className={styles.templateHeader}>
                      <Heading as="span" level="subsection">{template.name}</Heading>
                      <button
                        type="button"
                        className={clsx(styles.favouriteButton, isFavourite && styles.favouriteActive)}
                        onClick={(event) => {
                          event.stopPropagation();
                          setFavoriteTemplateIds((prev) =>
                            prev.includes(template.id)
                              ? prev.filter((id) => id !== template.id)
                              : [...prev, template.id]
                          );
                        }}
                        aria-pressed={isFavourite}
                        aria-label={isFavourite ? 'Remove from favourites' : 'Save template as favourite'}
                      >
                        ★
                      </button>
                    </div>
                    <Text tone="muted">{template.description ?? 'No description provided'}</Text>
                    <dl className={styles.definitionList}>
                      <div>
                        <dt>CPU</dt>
                        <dd>{template.resources.cpu}</dd>
                      </div>
                      <div>
                        <dt>Memory (GB)</dt>
                        <dd>{template.resources.memoryGb}</dd>
                      </div>
                      <div>
                        <dt>GPU</dt>
                        <dd>{template.resources.gpu ?? '—'}</dd>
                      </div>
                    </dl>
                  </button>
                );
                })}
              </div>
            ) : (
              <div className={styles.emptyState}>
                <Heading as="h4" level="subsection">No resource templates yet</Heading>
                <Text tone="muted">
                  Create a resource template in the{' '}
                  <Link to="/trend/templates" className={styles.inlineLink}>
                    template manager
                  </Link>{' '}
                  to launch a job.
                </Text>
              </div>
            )}
          </div>
          <button
            type="submit"
            className={styles.primaryButton}
            disabled={submitting || templates.length === 0}
          >
            {submitting ? 'Submitting…' : jobType === 'train' ? 'Launch training job' : 'Launch optimisation sweep'}
          </button>
          {submitMessage && <Text tone="muted">{submitMessage}</Text>}
        </form>
      </PanelCard>
      {selectedTemplate && (
        <PanelCard title="Template preview">
          <Heading as="h3" level="subsection">{selectedTemplate.name}</Heading>
          <Text tone="muted">{selectedTemplate.description ?? 'No description provided'}</Text>
          <div className={styles.previewGrid}>
            <div>
              <Heading as="span" level="subsection">CPU</Heading>
              <Text>{selectedTemplate.resources.cpu}</Text>
            </div>
            <div>
              <Heading as="span" level="subsection">Memory</Heading>
              <Text>{selectedTemplate.resources.memoryGb} GB</Text>
            </div>
            <div>
              <Heading as="span" level="subsection">GPU</Heading>
              <Text>{selectedTemplate.resources.gpu ?? 'None'}</Text>
            </div>
          </div>
        </PanelCard>
      )}
    </div>
  );
}

export default JobCreationWizard;
