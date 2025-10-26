import { useEffect } from 'react';
import { PanelCard, Heading, Text } from '@ui-kit';
import { useAppDispatch, useAppSelector } from '../../../store/hooks';
import { modelOpsClient } from '../../../services/api/client';
import { setJobs, type JobSummary } from '../../../store/slices/jobsSlice';
import { setRegistry, type ModelRegistryEntry } from '../../../store/slices/registrySlice';
import styles from './TrendOverview.module.css';

function TrendOverview() {
  const dispatch = useAppDispatch();
  const jobs = useAppSelector((state) => state.jobs.items.slice(0, 5));
  const registry = useAppSelector((state) => state.registry.entries.slice(0, 5));

  useEffect(() => {
    async function hydrate() {
      try {
        const [jobsResponse, registryResponse] = await Promise.all([
          modelOpsClient.get<{ jobs: JobSummary[] }>('jobs'),
          modelOpsClient.get<{ registry: ModelRegistryEntry[] }>('registry')
        ]);
        if (jobsResponse?.jobs) {
          dispatch(setJobs(jobsResponse.jobs));
        }
        if (registryResponse?.registry) {
          dispatch(setRegistry(registryResponse.registry));
        }
      } catch (error) {
        console.warn('Failed to load model-ops data', error);
      }
    }

    if (!jobs.length || !registry.length) {
      void hydrate();
    }
  }, [dispatch, jobs.length, registry.length]);

  return (
    <div className={styles.grid}>
      <PanelCard title="Latest Jobs">
        {jobs.length ? (
          jobs.map((job) => (
            <div key={job.id} className={styles.jobRow}>
              <Heading as="h3" level="subsection">
                {job.name}
              </Heading>
              <Text tone="muted">{job.status}</Text>
            </div>
          ))
        ) : (
          <Text tone="muted">No jobs yet. Ingesting signals...</Text>
        )}
      </PanelCard>
      <PanelCard title="Registry Overview">
        {registry.length ? (
          registry.map((entry) => (
            <div key={entry.id} className={styles.registryRow}>
              <Heading as="h3" level="subsection">
                {entry.name}
              </Heading>
              <Text tone="muted">v{entry.version}</Text>
            </div>
          ))
        ) : (
          <Text tone="muted">Connect to the registry service to view models.</Text>
        )}
      </PanelCard>
    </div>
  );
}

export default TrendOverview;
