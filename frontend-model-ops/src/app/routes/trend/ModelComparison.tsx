import { useEffect, useMemo, useState } from 'react';
import { PanelCard, Heading, Text } from '@ui-kit';
import clsx from 'clsx';
import { modelOpsClient } from '../../../services/api/client';
import styles from './ModelComparison.module.css';

interface ModelSummary {
  name: string;
  displayName?: string;
  latestVersion?: string;
}

interface ModelRegistryResponse {
  models: ModelSummary[];
}

interface VersionMetric {
  name: string;
  value: number;
  unit?: string;
}

interface ModelVersion {
  id: string;
  version: string;
  createdAt: string;
  status: string;
  evaluation: VersionMetric[];
  fusion: {
    strategy: string;
    window: string;
    lookback: string;
  };
  isActive?: boolean;
}

interface VersionResponse {
  versions: ModelVersion[];
}

function ModelComparison() {
  const [models, setModels] = useState<ModelSummary[]>([]);
  const [selectedModel, setSelectedModel] = useState('');
  const [versions, setVersions] = useState<ModelVersion[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [activating, setActivating] = useState<string | null>(null);

  useEffect(() => {
    async function loadModels() {
      try {
        const response = await modelOpsClient.get<ModelRegistryResponse>('models');
        setModels(response.models ?? []);
        if (response.models?.length && !selectedModel) {
          setSelectedModel(response.models[0].name);
        }
      } catch (err) {
        console.warn('Failed to load registered models', err);
        setError('Unable to load model registry.');
      }
    }

    void loadModels();
  }, [selectedModel]);

  useEffect(() => {
    if (!selectedModel) {
      setVersions([]);
      return;
    }

    async function loadVersions() {
      try {
        const response = await modelOpsClient.get<VersionResponse>(`models/${selectedModel}/versions`);
        setVersions(response.versions ?? []);
        setError(null);
      } catch (err) {
        console.warn('Failed to load model versions', err);
        setVersions([]);
        setError('Unable to load model versions for the selected model.');
      }
    }

    void loadVersions();
  }, [selectedModel]);

  const orderedVersions = useMemo(
    () =>
      [...versions].sort(
        (a, b) => new Date(b.createdAt).getTime() - new Date(a.createdAt).getTime()
      ),
    [versions]
  );

  async function handleActivate(version: ModelVersion) {
    setActivating(version.id);
    try {
      await modelOpsClient.post(`models/${selectedModel}/${version.version}/activate`, {});
      setVersions((prev) =>
        prev.map((item) => ({
          ...item,
          isActive: item.id === version.id
        }))
      );
    } catch (err) {
      console.error('Failed to activate model version', err);
    } finally {
      setActivating(null);
    }
  }

  return (
    <div className={styles.wrapper}>
      <PanelCard title="Model selection">
        <label className={styles.label}>
          Choose model
          <select
            value={selectedModel}
            onChange={(event) => setSelectedModel(event.target.value)}
            className={styles.select}
          >
            {models.map((model) => (
              <option key={model.name} value={model.name}>
                {model.displayName ?? model.name}
              </option>
            ))}
          </select>
        </label>
        <Text tone="muted">
          View evaluation metrics and fusion metadata for each version. Activate the best candidate
          with a single click.
        </Text>
      </PanelCard>
      <PanelCard title="Version comparison">
        {error ? (
          <Text className={styles.error}>{error}</Text>
        ) : orderedVersions.length === 0 ? (
          <Text tone="muted">No versions published for this model yet.</Text>
        ) : (
          <div className={styles.tableWrapper}>
            <table className={styles.table}>
              <thead>
                <tr>
                  <th>Version</th>
                  <th>Status</th>
                  <th>Fusion</th>
                  <th>Evaluation metrics</th>
                  <th>Published</th>
                  <th>Actions</th>
                </tr>
              </thead>
              <tbody>
                {orderedVersions.map((version) => (
                  <tr key={version.id} className={clsx(version.isActive && styles.activeRow)}>
                    <td>
                      <Heading as="span" level="subsection">v{version.version}</Heading>
                    </td>
                    <td>{version.status}</td>
                    <td>
                      <ul className={styles.fusionList}>
                        <li>Strategy: {version.fusion.strategy}</li>
                        <li>Window: {version.fusion.window}</li>
                        <li>Lookback: {version.fusion.lookback}</li>
                      </ul>
                    </td>
                    <td>
                      <dl className={styles.metricList}>
                        {version.evaluation.map((metric) => (
                          <div key={metric.name}>
                            <dt>{metric.name}</dt>
                            <dd>
                              {metric.value}
                              {metric.unit ? ` ${metric.unit}` : ''}
                            </dd>
                          </div>
                        ))}
                      </dl>
                    </td>
                    <td>{new Date(version.createdAt).toLocaleString()}</td>
                    <td>
                      <button
                        type="button"
                        onClick={() => handleActivate(version)}
                        disabled={version.isActive || activating === version.id}
                        className={styles.activateButton}
                      >
                        {version.isActive ? 'Active' : activating === version.id ? 'Activating…' : 'Activate'}
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </PanelCard>
    </div>
  );
}

export default ModelComparison;
