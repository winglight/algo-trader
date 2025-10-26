import { useEffect } from 'react';
import { PanelCard, Heading, Text } from '@ui-kit';
import { newsClient } from '../../../services/api/client';
import { useAppDispatch, useAppSelector } from '../../../store/hooks';
import { appendEvent } from '../../../store/slices/eventsSlice';
import styles from './NewsDashboard.module.css';

interface HeadlineResponse {
  id: string;
  title: string;
  summary: string;
  sentiment: 'bullish' | 'neutral' | 'bearish';
}

function NewsDashboard() {
  const dispatch = useAppDispatch();
  const headlines = useAppSelector((state) => state.events.buffer.headlines ?? []);

  useEffect(() => {
    async function fetchHeadlines() {
      try {
        const response = await newsClient.get<{ headlines: HeadlineResponse[] }>('headlines');
        response.headlines?.forEach((headline) => {
          dispatch(
            appendEvent({
              id: headline.id,
              channel: 'headlines',
              payload: headline,
              receivedAt: new Date().toISOString()
            })
          );
        });
      } catch (error) {
        console.warn('Failed to load headlines', error);
      }
    }

    if (!headlines.length) {
      void fetchHeadlines();
    }
  }, [dispatch, headlines.length]);

  return (
    <div className={styles.grid}>
      <PanelCard title="Market Headlines">
        {headlines.length ? (
          headlines.map((entry) => {
            const payload = entry.payload as HeadlineResponse;
            return (
              <article key={entry.id} className={styles.headline}>
                <Heading as="h3" level="subsection">
                  {payload.title}
                </Heading>
                <Text tone="muted">{payload.summary}</Text>
                <span className={styles.sentiment} data-tone={payload.sentiment}>
                  {payload.sentiment}
                </span>
              </article>
            );
          })
        ) : (
          <Text tone="muted">Waiting for the first batch of news events.</Text>
        )}
      </PanelCard>
      <PanelCard title="Streaming Channels">
        <Text tone="muted">Connect your LLM event streams to populate this panel.</Text>
      </PanelCard>
    </div>
  );
}

export default NewsDashboard;
