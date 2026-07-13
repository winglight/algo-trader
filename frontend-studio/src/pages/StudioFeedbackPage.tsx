import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { fetchCloudFeedback, type CloudFeedbackItem } from '../services/studioApi';
import { formatBrowserDateTime } from '../utils/time';
import styles from './StudioFeedbackPage.module.css';

export default function StudioFeedbackPage() {
  const [items, setItems] = useState<CloudFeedbackItem[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    void fetchCloudFeedback().then((response) => {
      setItems(response.items);
      setSelectedId(response.items[0]?.id ?? null);
    }).catch((loadError) => setError(loadError instanceof Error ? loadError.message : 'Unable to load feedback'));
  }, []);
  const selected = items.find((item) => item.id === selectedId) ?? null;
  return <main className={styles.page}>
    <header className={styles.header}><div><p>Account</p><h1>Feedback</h1></div><Link to="/workflows">Back to Studio</Link></header>
    {error ? <p className={styles.error}>{error}</p> : null}
    <section className={styles.workspace}>
      <aside className={styles.list}><h2>Your feedback</h2>{items.length ? items.map((item) => <button type="button" key={item.id} className={item.id === selectedId ? styles.selected : ''} onClick={() => setSelectedId(item.id)}><strong>{String(item.feedbackTopic || 'Feedback')}</strong><span>{String(item.message || '').slice(0, 90)}</span><time>{item.createdAt ? formatBrowserDateTime(item.createdAt) : '—'}</time></button>) : <p>No feedback submitted yet.</p>}</aside>
      <article className={styles.detail}>{selected ? <><div className={styles.detailHeader}><div><p>{String(selected.feedbackTopic || 'Feedback')}</p><h2>{selected.status || 'open'}</h2></div><time>{selected.createdAt ? formatBrowserDateTime(selected.createdAt) : '—'}</time></div><section><h3>Your message</h3><p>{String(selected.message || '')}</p></section><section><h3>Response</h3><p>{String(selected.response || 'No response yet.')}</p></section></> : <p>Select feedback to view details.</p>}</article>
    </section>
  </main>;
}
