import { useEffect, useMemo, useState, type ReactNode } from 'react';
import type { StudioCreditEstimates } from '@services/studioApi';
import styles from './StudioGuidance.module.css';

export type GuidanceStep = {
  title: string;
  body: ReactNode;
};

const storageKey = (id: string) => `strategy-studio.guidance.${id}`;

export function useOnceGuidance(id: string, enabled = true) {
  const [open, setOpen] = useState(false);
  useEffect(() => {
    if (!enabled || typeof window === 'undefined') return;
    if (window.localStorage.getItem(storageKey(id)) === 'done') return;
    setOpen(true);
  }, [enabled, id]);
  const close = () => {
    setOpen(false);
    if (typeof window !== 'undefined') {
      window.localStorage.setItem(storageKey(id), 'done');
    }
  };
  return { open, close };
}

export function GuidedIntro({
  open,
  title,
  steps,
  onClose
}: {
  open: boolean;
  title: string;
  steps: GuidanceStep[];
  onClose: () => void;
}) {
  if (!open) return null;
  return (
    <div className={styles.overlay} role="presentation">
      <div className={styles.card} role="dialog" aria-modal="true" aria-label={title}>
        <div className={styles.header}>
          <div>
            <span className={styles.eyebrow}>First-time guide</span>
            <h2>{title}</h2>
          </div>
          <button type="button" className={styles.closeButton} onClick={onClose} aria-label="Close guide">
            x
          </button>
        </div>
        <div className={styles.stepList}>
          {steps.map((step, index) => (
            <section key={step.title} className={styles.step}>
              <span className={styles.stepNumber}>{index + 1}</span>
              <div>
                <h3>{step.title}</h3>
                <div className={styles.stepBody}>{step.body}</div>
              </div>
            </section>
          ))}
        </div>
        <div className={styles.actions}>
          <button type="button" onClick={onClose}>
            Got it
          </button>
        </div>
      </div>
    </div>
  );
}

export function CreditCostMark({
  estimateKey,
  estimates
}: {
  estimateKey: string;
  estimates?: StudioCreditEstimates | null;
}) {
  const item = estimates?.items?.[estimateKey];
  const estimateLabel = useMemo(() => {
    if (!item) return null;
    const minCredits = Number(item.minCredits ?? item.credits);
    const maxCredits = Number(item.maxCredits ?? item.credits);
    if (Number.isFinite(minCredits) && Number.isFinite(maxCredits) && minCredits !== maxCredits) {
      return `${minCredits}-${maxCredits} credits`;
    }
    return `${item.credits} credits`;
  }, [item]);
  const title = useMemo(() => {
    if (!item) return 'Consumes credits. Estimate is not configured.';
    return `${item.label}: estimated ${estimateLabel}${item.description ? `\n${item.description}` : ''}`;
  }, [estimateLabel, item]);
  return (
    <span className={styles.creditMark} title={title} aria-label={title}>
      $
    </span>
  );
}

export function CreditIntro({
  open,
  estimates,
  onClose
}: {
  open: boolean;
  estimates?: StudioCreditEstimates | null;
  onClose: () => void;
}) {
  const items = Object.entries(estimates?.items ?? {}).filter(([, item]) => item.credits > 0);
  const formatEstimate = (item: { credits: number; minCredits?: number | null; maxCredits?: number | null }) => {
    const minCredits = Number(item.minCredits ?? item.credits);
    const maxCredits = Number(item.maxCredits ?? item.credits);
    if (Number.isFinite(minCredits) && Number.isFinite(maxCredits) && minCredits !== maxCredits) {
      return `${minCredits}-${maxCredits}`;
    }
    return `${item.credits}`;
  };
  return (
    <GuidedIntro
      open={open}
      title="Credits usage"
      onClose={onClose}
      steps={[
        {
          title: 'Credit-consuming actions',
          body: (
            <p>
              AI generation, idea crawling/evaluation, backtests, simulations, Monte Carlo analysis, and AI report
              evaluation can consume credits.
            </p>
          )
        },
        {
          title: 'Estimated cost markers',
          body: (
            <p>
              Buttons marked with <span className={styles.inlineCredit}>$</span> can consume credits. Hover the marker
              to see the current estimate maintained in Cloud Admin.
            </p>
          )
        },
        {
          title: 'Current estimates',
          body: (
            <div className={styles.estimateGrid}>
              {items.slice(0, 12).map(([key, item]) => (
                <div key={key}>
                  <span>{item.label}</span>
                  <strong>{formatEstimate(item)}</strong>
                </div>
              ))}
              {!items.length ? <p>No estimates are configured yet.</p> : null}
            </div>
          )
        }
      ]}
    />
  );
}
