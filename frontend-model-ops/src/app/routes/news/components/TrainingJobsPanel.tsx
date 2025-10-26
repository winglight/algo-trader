import { useState } from 'react';
import { PanelCard, Heading, Text } from '@ui-kit';
import { newsClient } from '../../../../services/api/client';
import type { CreatedTrainingJob, TrainJobResponse } from '../types';
import styles from './TrainingJobsPanel.module.css';

interface TrainingJobsPanelProps {
  jobs: DisplayJob[];
  onJobCreated: (job: CreatedTrainingJob) => void;
  onDataMutated: () => Promise<void> | void;
  pendingCount: number;
}

export interface DisplayJob extends CreatedTrainingJob {
  status: 'pending' | 'active' | 'completed';
  submittedAt: string;
}

function formatDate(input: string) {
  const parsed = new Date(input);
  if (Number.isNaN(parsed.getTime())) {
    return input;
  }
  return parsed.toLocaleString();
}

function renderStatus(status: DisplayJob['status']) {
  switch (status) {
    case 'active':
      return 'Active';
    case 'completed':
      return 'Completed';
    default:
      return 'Pending';
  }
}

function TrainingJobsPanel({ jobs, onJobCreated, onDataMutated, pendingCount }: TrainingJobsPanelProps) {
  const [dataset, setDataset] = useState('baseline');
  const [notes, setNotes] = useState('');
  const [learningRate, setLearningRate] = useState('');
  const [epochs, setEpochs] = useState('');
  const [dropout, setDropout] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [feedback, setFeedback] = useState<string | null>(null);

  async function handleSubmit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setSubmitting(true);
    setFeedback('Submitting training request to the news service…');

    const hyperparameters: Record<string, number> = {};
    if (learningRate) {
      hyperparameters.learning_rate = Number.parseFloat(learningRate);
    }
    if (epochs) {
      hyperparameters.epochs = Number.parseInt(epochs, 10);
    }
    if (dropout) {
      hyperparameters.dropout = Number.parseFloat(dropout);
    }

    try {
      const response = await newsClient.post<TrainJobResponse>('train_jobs', {
        dataset,
        notes: notes || undefined,
        hyperparameters: Object.keys(hyperparameters).length ? hyperparameters : undefined
      });
      onJobCreated({
        id: response.job_id,
        dataset,
        notes: notes || null,
        hyperparameters: Object.keys(hyperparameters).length ? hyperparameters : null,
        source: 'manual-submission'
      });
      setFeedback('Training job accepted. Monitor status below while the workers spin up.');
      setDataset('baseline');
      setNotes('');
      setLearningRate('');
      setEpochs('');
      setDropout('');
      await onDataMutated();
    } catch (error) {
      console.error('Failed to submit training job', error);
      setFeedback('Submission failed. Check connectivity to /news/train_jobs.');
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <PanelCard
      title="Training job orchestration"
      footer={feedback ? <Text tone="muted">{feedback}</Text> : undefined}
    >
      <form className={styles.form} onSubmit={handleSubmit}>
        <Heading as="h4" level="subsection">
          Launch new job
        </Heading>
        <label className={styles.field}>
          Dataset identifier
          <input value={dataset} onChange={(event) => setDataset(event.target.value)} required />
        </label>
        <label className={styles.field}>
          Notes
          <textarea value={notes} onChange={(event) => setNotes(event.target.value)} placeholder="Optional context" />
        </label>
        <div className={styles.hyperparameterGrid}>
          <label className={styles.field}>
            Learning rate
            <input
              type="number"
              step="0.0001"
              value={learningRate}
              onChange={(event) => setLearningRate(event.target.value)}
              placeholder="e.g. 0.0005"
            />
          </label>
          <label className={styles.field}>
            Epochs
            <input
              type="number"
              value={epochs}
              onChange={(event) => setEpochs(event.target.value)}
              placeholder="10"
            />
          </label>
          <label className={styles.field}>
            Dropout
            <input
              type="number"
              step="0.05"
              value={dropout}
              onChange={(event) => setDropout(event.target.value)}
              placeholder="0.1"
            />
          </label>
        </div>
        <button type="submit" className={styles.primaryButton} disabled={submitting}>
          {submitting ? 'Submitting…' : 'Submit training job'}
        </button>
      </form>
      <div className={styles.queueSummary}>
        <Heading as="h4" level="subsection">
          Queue health
        </Heading>
        <Text tone="muted">{pendingCount} jobs waiting in the repository queue.</Text>
      </div>
      <div className={styles.tableContainer}>
        <table className={styles.jobsTable}>
          <thead>
            <tr>
              <th>ID</th>
              <th>Dataset</th>
              <th>Status</th>
              <th>Submitted</th>
              <th>Hyperparameters</th>
              <th>Source</th>
            </tr>
          </thead>
          <tbody>
            {jobs.length === 0 ? (
              <tr>
                <td colSpan={6}>
                  <Text tone="muted">No jobs tracked this session.</Text>
                </td>
              </tr>
            ) : (
              jobs.map((job) => (
                <tr key={job.id}>
                  <td className={styles.mono}>{job.id}</td>
                  <td>{job.dataset}</td>
                  <td>
                    <span className={styles.statusBadge} data-status={job.status}>
                      {renderStatus(job.status)}
                    </span>
                  </td>
                  <td>{formatDate(job.submittedAt)}</td>
                  <td>
                    {job.hyperparameters ? (
                      <dl className={styles.metricList}>
                        {Object.entries(job.hyperparameters).map(([key, value]) => (
                          <div key={key}>
                            <dt>{key}</dt>
                            <dd>
                              {typeof value === 'object' && value !== null
                                ? JSON.stringify(value)
                                : String(value)}
                            </dd>
                          </div>
                        ))}
                      </dl>
                    ) : (
                      <Text tone="muted">Default hyperparameters</Text>
                    )}
                  </td>
                  <td>{job.source}</td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
    </PanelCard>
  );
}

export default TrainingJobsPanel;
