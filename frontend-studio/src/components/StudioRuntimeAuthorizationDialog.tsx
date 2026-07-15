import { useCallback, useEffect, useState } from 'react';
import {
  confirmCloudLocalBindRequest,
  fetchCloudLocalBindRequest,
  fetchCloudLocalEnvironments,
  type CloudLocalBindRequest,
  type CloudLocalEnvironment,
} from '../services/studioApi';
import { formatBrowserDateTime } from '../utils/time';
import styles from './StudioRuntimeAuthorizationDialog.module.css';

interface StudioRuntimeAuthorizationDialogProps {
  bindToken?: string | null;
  onClose: () => void;
}

export function StudioRuntimeAuthorizationDialog({ bindToken, onClose }: StudioRuntimeAuthorizationDialogProps) {
  const [request, setRequest] = useState<CloudLocalBindRequest | null>(null);
  const [environments, setEnvironments] = useState<CloudLocalEnvironment[]>([]);
  const [loading, setLoading] = useState(true);
  const [confirming, setConfirming] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [confirmed, setConfirmed] = useState<CloudLocalEnvironment | null>(null);

  const displayedEnvironments = environments.reduce<CloudLocalEnvironment[]>((items, environment) => {
    const installId = String(environment.metadata?.installId || '').trim();
    const identity = installId || String(environment.fingerprint || '').trim() || environment.id;
    if (items.some((item) => (String(item.metadata?.installId || '').trim() || String(item.fingerprint || '').trim() || item.id) === identity)) {
      return items;
    }
    items.push(environment);
    return items;
  }, []);

  const refresh = useCallback((includeBindRequest = true) => {
    setLoading(true);
    setError(null);
    const work: Promise<unknown>[] = [fetchCloudLocalEnvironments().then((response) => setEnvironments(response.items))];
    if (includeBindRequest && bindToken) work.push(fetchCloudLocalBindRequest(bindToken).then((response) => setRequest(response.request)));
    void Promise.all(work)
      .catch((loadError) => setError(loadError instanceof Error ? loadError.message : 'Unable to load local authorization.'))
      .finally(() => setLoading(false));
  }, [bindToken]);

  useEffect(() => { refresh(); }, [refresh]);

  const confirm = () => {
    if (!bindToken || confirming) return;
    setConfirming(true);
    setError(null);
    void confirmCloudLocalBindRequest(bindToken)
      .then((response) => {
        setConfirmed(response.environment);
        setRequest(null);
        if (window.opener && response.localOrigin) {
          window.opener.postMessage({
            type: 'ati-cloud-local-bind-complete',
            sessionToken: response.sessionToken,
            runtimeToken: response.runtimeToken,
            runtimeTokenExpiresAt: response.runtimeTokenExpiresAt,
            gatewayUrl: response.gatewayUrl,
          }, response.localOrigin);
        }
        refresh(false);
      })
      .catch((confirmError) => setError(confirmError instanceof Error ? confirmError.message : 'Unable to confirm binding.'))
      .finally(() => setConfirming(false));
  };

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !confirming) onClose();
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [confirming, onClose]);

  return (
    <div className={styles.backdrop} role="presentation" onMouseDown={(event) => {
      if (event.target === event.currentTarget && !confirming) onClose();
    }}>
      <section className={styles.dialog} role="dialog" aria-modal="true" aria-labelledby="runtime-authorization-title">
        <header className={styles.header}>
          <div><p>Account</p><h2 id="runtime-authorization-title">Local authorization</h2></div>
          <button type="button" className={styles.close} onClick={onClose} disabled={confirming} aria-label="Close local authorization dialog">×</button>
        </header>
        {loading ? <p className={styles.muted}>Loading local authorization…</p> : null}
        {error ? <div className={styles.error}><strong>Binding unavailable</strong><p>{error}</p></div> : null}
        {request ? (
          <section className={styles.confirmCard}>
            <p className={styles.kicker}>Confirm local environment</p>
            <h3>{request.name || 'Local environment'}</h3>
            <dl><div><dt>Installation</dt><dd>{request.installId || '—'}</dd></div><div><dt>Fingerprint</dt><dd>••••{request.fingerprintSuffix || '—'}</dd></div><div><dt>Expires</dt><dd>{request.expiresAt ? formatBrowserDateTime(request.expiresAt) : '—'}</dd></div></dl>
            <p>This binds the environment to the ATI account currently signed in to Studio. No machine identifier is entered or edited here.</p>
            <div className={styles.actions}><button type="button" className={styles.secondary} onClick={onClose}>Cancel</button><button type="button" disabled={confirming} onClick={confirm}>{confirming ? 'Confirming…' : 'Confirm binding'}</button></div>
          </section>
        ) : null}
        {confirmed ? <section className={styles.success}><strong>Binding confirmed</strong><p>{confirmed.name || 'Local environment'} is now authorized. Return to the local app to finish sync.</p></section> : null}
        <section className={styles.environments}><h3>Bound environments</h3>{displayedEnvironments.length ? <ul>{displayedEnvironments.map((environment) => <li key={environment.id}><strong>{environment.name || 'Local environment'}</strong><span>{environment.status || 'active'}</span></li>)}</ul> : <p className={styles.muted}>No environment is bound to this account.</p>}</section>
      </section>
    </div>
  );
}
