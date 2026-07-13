import { useCallback, useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import {
  fetchCloudBillingHistory,
  fetchCloudCreditLedger,
  type CloudBillingHistoryEntry,
  type CloudCreditLedgerEntry,
} from '../services/studioApi';
import { formatBrowserDateTime } from '../utils/time';
import styles from './StudioAccountHistoryPage.module.css';

type PageKind = 'billing' | 'credits';

const PAGE_SIZE = 25;

export default function StudioAccountHistoryPage({ kind }: { kind: PageKind }) {
  const [page, setPage] = useState(1);
  const [total, setTotal] = useState(0);
  const [billing, setBilling] = useState<CloudBillingHistoryEntry[]>([]);
  const [credits, setCredits] = useState<CloudCreditLedgerEntry[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const refresh = useCallback(() => {
    setLoading(true);
    setError(null);
    const request = kind === 'billing'
      ? fetchCloudBillingHistory({ page, pageSize: PAGE_SIZE })
      : fetchCloudCreditLedger({ page, pageSize: PAGE_SIZE });
    void request.then((response) => {
      setTotal(response.total);
      if (kind === 'billing') setBilling(response.items as CloudBillingHistoryEntry[]);
      else setCredits(response.items as CloudCreditLedgerEntry[]);
    }).catch((requestError) => setError(requestError instanceof Error ? requestError.message : 'Unable to load account history'))
      .finally(() => setLoading(false));
  }, [kind, page]);

  useEffect(() => { refresh(); }, [refresh]);
  const maxPage = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const title = kind === 'billing' ? 'Billing history' : 'Credits history';
  return (
    <main className={styles.page}>
      <header className={styles.header}><div><p>Account</p><h1>{title}</h1></div><Link to="/workflows">Back to Studio</Link></header>
      <section className={styles.panel}>
        {error ? <p className={styles.error}>{error}</p> : null}
        {loading ? <p>Loading…</p> : null}
        {!loading && kind === 'billing' ? <BillingTable items={billing} /> : null}
        {!loading && kind === 'credits' ? <CreditsTable items={credits} /> : null}
        {!loading && total === 0 ? <p className={styles.empty}>No {kind === 'billing' ? 'billing' : 'credit'} records yet.</p> : null}
        <footer className={styles.pagination}><span>{total} records</span><div><button disabled={page <= 1} onClick={() => setPage((value) => value - 1)}>Previous</button><span>Page {page} / {maxPage}</span><button disabled={page >= maxPage} onClick={() => setPage((value) => value + 1)}>Next</button></div></footer>
      </section>
    </main>
  );
}

function BillingTable({ items }: { items: CloudBillingHistoryEntry[] }) {
  return <div className={styles.tableWrap}><table><thead><tr><th>Time</th><th>Plan</th><th>Event</th><th>Status</th><th>Provider</th></tr></thead><tbody>{items.map((item) => <tr key={item.id}><td>{item.createdAt ? formatBrowserDateTime(item.createdAt) : '—'}</td><td>{item.planCode || '—'}</td><td>{item.eventType || '—'}</td><td>{item.status || (item.handled ? 'processed' : 'pending')}</td><td>{item.provider || '—'}</td></tr>)}</tbody></table></div>;
}

function CreditsTable({ items }: { items: CloudCreditLedgerEntry[] }) {
  return <div className={styles.tableWrap}><table><thead><tr><th>Time</th><th>Change</th><th>Balance</th><th>Source</th><th>Reason</th></tr></thead><tbody>{items.map((item) => <tr key={item.id}><td>{item.createdAt ? formatBrowserDateTime(item.createdAt) : '—'}</td><td className={item.creditsDelta < 0 ? styles.negative : styles.positive}>{item.creditsDelta > 0 ? '+' : ''}{item.creditsDelta}</td><td>{item.balanceAfter}</td><td>{item.source || '—'}</td><td>{item.reason || '—'}</td></tr>)}</tbody></table></div>;
}

