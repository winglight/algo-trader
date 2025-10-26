import { useEffect, useMemo, useState } from 'react';
import { PanelCard, Heading, Text } from '@ui-kit';
import clsx from 'clsx';
import { modelOpsClient } from '../../../services/api/client';
import styles from './ExperimentDashboard.module.css';

interface StageMetric {
  name: string;
  value: number;
  unit?: string;
}

interface StageProgress {
  stage: string;
  status: 'pending' | 'running' | 'completed' | 'failed';
  metrics: StageMetric[];
  updatedAt: string;
}

interface ExperimentProgress {
  id: string;
  jobName: string;
  jobType: 'train' | 'optimize';
  status: 'pending' | 'running' | 'completed' | 'failed';
  stages: StageProgress[];
  submittedAt: string;
}

interface ProgressResponse {
  experiments: ExperimentProgress[];
}

function statusLabel(status: StageProgress['status']) {
  switch (status) {
    case 'completed':
      return 'Completed';
    case 'running':
      return 'Running';
    case 'failed':
      return 'Failed';
    default:
      return 'Pending';
  }
}

function ExperimentDashboard() {
  const [experiments, setExperiments] = useState<ExperimentProgress[]>([]);
  const [lastUpdated, setLastUpdated] = useState<string>('');
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [isLive, setIsLive] = useState(false);

  useEffect(() => {
    let isMounted = true;
    async function load() {
      try {
        const response = await modelOpsClient.get<ProgressResponse>('experiments/progress');
        if (isMounted) {
          setExperiments(response.experiments ?? []);
          setLastUpdated(new Date().toLocaleTimeString());
          setErrorMessage(null);
        }
      } catch (error) {
        console.warn('Failed to load experiment progress', error);
        if (isMounted) {
          setErrorMessage('Unable to fetch experiment progress history.');
        }
      }
    }

    void load();
    const interval = setInterval(() => void load(), 15000);
    return () => {
      isMounted = false;
      clearInterval(interval);
    };
  }, []);

  useEffect(() => {
    const url = modelOpsClient.resolve('experiments/events');
    const source = new EventSource(url);
    setIsLive(true);

    source.onmessage = (event) => {
      try {
        const payload = JSON.parse(event.data) as ExperimentProgress;
        setExperiments((prev) => {
          const next = prev.filter((item) => item.id !== payload.id);
          return [payload, ...next];
        });
        setLastUpdated(new Date().toLocaleTimeString());
      } catch (error) {
        console.warn('Malformed experiment progress event', error);
      }
    };

    source.onerror = () => {
      setIsLive(false);
    };

    return () => {
      source.close();
    };
  }, []);

  const sortedExperiments = useMemo(
    () =>
      [...experiments].sort((a, b) =>
        new Date(b.submittedAt).getTime() - new Date(a.submittedAt).getTime()
      ),
    [experiments]
  );

  return (
    <div className={styles.wrapper}>
      <PanelCard
        title="Live experiment dashboard"
        footer={
          <Text tone="muted">
            Last updated {lastUpdated || '—'} · {isLive ? 'Live stream connected' : 'Polling only'}
          </Text>
        }
      >
        {errorMessage ? (
          <Text className={styles.error}>{errorMessage}</Text>
        ) : (
          <div className={styles.list}>
            {sortedExperiments.length === 0 ? (
              <Text tone="muted">No experiments yet. Launch a training job to begin tracking.</Text>
            ) : (
              sortedExperiments.map((experiment) => (
                <article key={experiment.id} className={styles.card}>
                  <header className={styles.cardHeader}>
                    <div>
                      <Heading as="h3" level="subsection">{experiment.jobName}</Heading>
                      <Text tone="muted">{experiment.jobType === 'train' ? 'Training job' : 'Optimisation job'}</Text>
                    </div>
                    <span className={clsx(styles.status, styles[`status-${experiment.status}`])}>
                      {statusLabel(experiment.status)}
                    </span>
                  </header>
                  <div className={styles.stageGrid}>
                    {experiment.stages.map((stage) => (
                      <section key={stage.stage} className={styles.stage}>
                        <header className={styles.stageHeader}>
                          <Heading as="h4" level="subsection">{stage.stage}</Heading>
                          <span className={clsx(styles.statusPill, styles[`status-${stage.status}`])}>
                            {statusLabel(stage.status)}
                          </span>
                        </header>
                        <dl className={styles.metricList}>
                          {stage.metrics.map((metric) => (
                            <div key={metric.name}>
                              <dt>{metric.name}</dt>
                              <dd>
                                {metric.value}
                                {metric.unit ? ` ${metric.unit}` : ''}
                              </dd>
                            </div>
                          ))}
                        </dl>
                        <Text tone="muted" className={styles.timestamp}>
                          Updated {new Date(stage.updatedAt).toLocaleTimeString()}
                        </Text>
                      </section>
                    ))}
                  </div>
                  <footer className={styles.cardFooter}>
                    <Text tone="muted">Submitted {new Date(experiment.submittedAt).toLocaleString()}</Text>
                  </footer>
                </article>
              ))
            )}
          </div>
        )}
      </PanelCard>
    </div>
  );
}

export default ExperimentDashboard;
