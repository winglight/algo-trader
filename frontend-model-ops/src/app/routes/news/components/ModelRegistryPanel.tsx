import { useEffect, useMemo, useState } from 'react';
import { PanelCard, Heading, Text } from '@ui-kit';
import { newsClient } from '../../../../services/api/client';
import type { ModelMetadata } from '../types';
import styles from './ModelRegistryPanel.module.css';

interface ModelRegistryPanelProps {
  activeModel: ModelMetadata | null;
  onModelActivated: (model: ModelMetadata) => void;
  onRegistryMutated: () => Promise<void> | void;
}

function formatDate(input: string) {
  const parsed = new Date(input);
  if (Number.isNaN(parsed.getTime())) {
    return input;
  }
  return parsed.toLocaleString();
}

function upsertModel(models: ModelMetadata[], model: ModelMetadata) {
  const idx = models.findIndex((entry) => entry.version === model.version);
  if (idx >= 0) {
    const copy = models.slice();
    copy[idx] = model;
    return copy;
  }
  return [model, ...models];
}

function ModelRegistryPanel({ activeModel, onModelActivated, onRegistryMutated }: ModelRegistryPanelProps) {
  const [models, setModels] = useState<ModelMetadata[]>([]);
  const [lookupVersion, setLookupVersion] = useState('');
  const [registerVersion, setRegisterVersion] = useState('');
  const [registerDescription, setRegisterDescription] = useState('');
  const [registerAccuracy, setRegisterAccuracy] = useState('');
  const [registerLatency, setRegisterLatency] = useState('');
  const [feedback, setFeedback] = useState<string | null>(null);
  const [isLoading, setIsLoading] = useState(false);

  useEffect(() => {
    if (activeModel) {
      setModels((current) => upsertModel(current, activeModel));
    }
  }, [activeModel]);

  const activeVersion = activeModel?.version;

  async function handleLookup(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!lookupVersion.trim()) {
      return;
    }
    setIsLoading(true);
    setFeedback(`Fetching metadata for ${lookupVersion.trim()}…`);
    try {
      const model = await newsClient.get<ModelMetadata>(`models/${encodeURIComponent(lookupVersion.trim())}`);
      setModels((current) => upsertModel(current, model));
      setFeedback(`Loaded metadata for ${model.version}.`);
    } catch (error) {
      console.error('Failed to fetch model metadata', error);
      setFeedback('Model lookup failed. Ensure the version exists in the registry.');
    } finally {
      setIsLoading(false);
    }
  }

  async function handleRegister(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!registerVersion.trim()) {
      setFeedback('Enter a version identifier before registering a model.');
      return;
    }
    setIsLoading(true);
    setFeedback(`Registering ${registerVersion.trim()} with the news service…`);

    const metrics: Record<string, number> = {};
    if (registerAccuracy) {
      metrics.accuracy = Number.parseFloat(registerAccuracy);
    }
    if (registerLatency) {
      metrics.latency_ms = Number.parseFloat(registerLatency);
    }

    try {
      const model = await newsClient.post<ModelMetadata>('models/register', {
        version: registerVersion.trim(),
        description: registerDescription || undefined,
        metrics
      });
      setModels((current) => upsertModel(current, model));
      setRegisterVersion('');
      setRegisterDescription('');
      setRegisterAccuracy('');
      setRegisterLatency('');
      setFeedback(`Registered ${model.version}. Activate it once validation completes.`);
      await onRegistryMutated();
    } catch (error) {
      console.error('Failed to register model', error);
      setFeedback('Registration failed. Check the API logs for the root cause.');
    } finally {
      setIsLoading(false);
    }
  }

  async function handleActivate(version: string) {
    setIsLoading(true);
    setFeedback(`Activating ${version}…`);
    try {
      const model = await newsClient.post<ModelMetadata>(`models/${encodeURIComponent(version)}/activate`, {});
      setModels((current) => upsertModel(current, model));
      onModelActivated(model);
      setFeedback(`Model ${model.version} is now active.`);
      await onRegistryMutated();
    } catch (error) {
      console.error('Failed to activate model', error);
      setFeedback('Activation failed. Ensure the version is registered and accessible.');
    } finally {
      setIsLoading(false);
    }
  }

  const sortedModels = useMemo(
    () =>
      models
        .slice()
        .sort((a, b) => new Date(b.registered_at).getTime() - new Date(a.registered_at).getTime()),
    [models]
  );

  return (
    <PanelCard
      title="Model registry"
      footer={feedback ? <Text tone="muted">{feedback}</Text> : undefined}
    >
      <form className={styles.lookupForm} onSubmit={handleLookup}>
        <Heading as="h4" level="subsection">
          Load version metadata
        </Heading>
        <div className={styles.fieldRow}>
          <input
            value={lookupVersion}
            onChange={(event) => setLookupVersion(event.target.value)}
            placeholder="news-v1"
          />
          <button type="submit" disabled={isLoading}>
            Fetch
          </button>
        </div>
      </form>
      <form className={styles.registerForm} onSubmit={handleRegister}>
        <Heading as="h4" level="subsection">
          Register evaluated model
        </Heading>
        <label className={styles.field}>
          Version
          <input
            value={registerVersion}
            onChange={(event) => setRegisterVersion(event.target.value)}
            placeholder="news-v2"
            required
          />
        </label>
        <label className={styles.field}>
          Description
          <textarea
            value={registerDescription}
            onChange={(event) => setRegisterDescription(event.target.value)}
            placeholder="Key improvements or dataset context"
          />
        </label>
        <div className={styles.metricsGrid}>
          <label className={styles.field}>
            Accuracy
            <input
              type="number"
              step="0.0001"
              value={registerAccuracy}
              onChange={(event) => setRegisterAccuracy(event.target.value)}
              placeholder="0.87"
            />
          </label>
          <label className={styles.field}>
            Latency (ms)
            <input
              type="number"
              step="1"
              value={registerLatency}
              onChange={(event) => setRegisterLatency(event.target.value)}
              placeholder="125"
            />
          </label>
        </div>
        <button type="submit" disabled={isLoading}>
          Register model
        </button>
      </form>
      <div className={styles.registryList}>
        {sortedModels.length === 0 ? (
          <Text tone="muted">No models discovered yet. Register versions as they complete evaluation.</Text>
        ) : (
          <ul>
            {sortedModels.map((model) => (
              <li key={model.version} className={styles.entry} data-active={model.version === activeVersion}>
                <div className={styles.entryHeader}>
                  <Heading as="h4" level="caption">
                    {model.version}
                  </Heading>
                  <button type="button" onClick={() => handleActivate(model.version)} disabled={isLoading}>
                    Activate
                  </button>
                </div>
                <Text tone="muted">Registered {formatDate(model.registered_at)}</Text>
                {model.description ? <Text tone="muted">{model.description}</Text> : null}
                <dl className={styles.metricList}>
                  {Object.entries(model.metrics ?? {}).map(([key, value]) => (
                    <div key={key}>
                      <dt>{key}</dt>
                      <dd>{value}</dd>
                    </div>
                  ))}
                </dl>
                {model.version === activeVersion ? (
                  <span className={styles.activeBadge}>Active</span>
                ) : null}
              </li>
            ))}
          </ul>
        )}
      </div>
    </PanelCard>
  );
}

export default ModelRegistryPanel;
