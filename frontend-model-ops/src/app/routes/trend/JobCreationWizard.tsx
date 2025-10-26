import { useEffect, useMemo, useState } from 'react';
import { PanelCard, Heading, Text } from '@ui-kit';
import clsx from 'clsx';
import { modelOpsClient } from '../../../services/api/client';
import styles from './JobCreationWizard.module.css';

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

const FAVORITES_KEY = 'modelOps.favoriteResourceTemplates';

function JobCreationWizard() {
  const [jobType, setJobType] = useState<JobType>('train');
  const [name, setName] = useState('');
  const [datasetId, setDatasetId] = useState('');
  const [templates, setTemplates] = useState<ResourceTemplate[]>([]);
  const [defaults, setDefaults] = useState<FusionDefaults | null>(null);
  const [syntheticControls, setSyntheticControls] = useState<SyntheticControls | null>(null);
  const [selectedTemplateId, setSelectedTemplateId] = useState('');
  const [useSyntheticRows, setUseSyntheticRows] = useState(true);
  const [syntheticRowLimit, setSyntheticRowLimit] = useState(0);
  const [syntheticNoise, setSyntheticNoise] = useState(0);
  const [favoriteTemplateIds, setFavoriteTemplateIds] = useState<string[]>([]);
  const [submitting, setSubmitting] = useState(false);
  const [submitMessage, setSubmitMessage] = useState<string | null>(null);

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
    async function loadDefaults() {
      try {
        const [defaultsResponse, templateResponse] = await Promise.all([
          modelOpsClient.get<DefaultsResponse>('fusion/defaults'),
          modelOpsClient.get<TemplateResponse>('resources/templates')
        ]);
        setDefaults(defaultsResponse.defaults);
        setSyntheticControls(defaultsResponse.synthetic);
        setTemplates(templateResponse.templates ?? []);
        if (defaultsResponse.synthetic) {
          setSyntheticRowLimit(defaultsResponse.synthetic.maxRows);
          setSyntheticNoise(defaultsResponse.synthetic.noiseLevel);
        }
        if (templateResponse.templates?.length) {
          setSelectedTemplateId(templateResponse.templates[0].id);
        }
      } catch (error) {
        console.warn('Unable to load job wizard defaults', error);
      }
    }

    void loadDefaults();
  }, []);

  useEffect(() => {
    localStorage.setItem(FAVORITES_KEY, JSON.stringify(favoriteTemplateIds));
  }, [favoriteTemplateIds]);

  const selectedTemplate = useMemo(
    () => templates.find((template) => template.id === selectedTemplateId) ?? null,
    [templates, selectedTemplateId]
  );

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

    try {
      const payload = {
        name,
        datasetId,
        templateId: selectedTemplateId,
        useSyntheticRows,
        syntheticRows: useSyntheticRows
          ? {
              maxRows: syntheticRowLimit,
              noiseLevel: syntheticNoise
            }
          : null
      };
      await modelOpsClient.post(endpoint, payload);
      setSubmitMessage('Job submitted successfully. Track its progress from the experiments dashboard.');
      setName('');
      setDatasetId('');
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
            <input value={name} onChange={(event) => setName(event.target.value)} placeholder="Alpha Fusion" required />
          </label>
          <label className={styles.label}>
            Dataset ID
            <input
              value={datasetId}
              onChange={(event) => setDatasetId(event.target.value)}
              placeholder="cache:btc-usdt-1h"
              required
            />
          </label>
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
                    step={100}
                    disabled={!useSyntheticRows}
                  />
                </label>
                <label className={styles.label}>
                  Noise level (%)
                  <input
                    type="number"
                    value={syntheticNoise}
                    onChange={(event) => setSyntheticNoise(Number(event.target.value))}
                    min={0}
                    max={50}
                    disabled={!useSyntheticRows}
                  />
                </label>
                {syntheticControls?.seasonalResample && (
                  <Text tone="muted">Resampling cadence: {syntheticControls.seasonalResample}</Text>
                )}
              </div>
            </div>
          )}
          <div>
            <Heading as="h3" level="subsection">Resource template</Heading>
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
          </div>
          <button type="submit" className={styles.primaryButton} disabled={submitting}>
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
