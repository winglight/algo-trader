import { useEffect, useMemo, useState } from 'react';
import type { CloudMembershipPlan } from '../services/studioApi';
import styles from './StudioAccountDialogs.module.css';

export type UpgradeContext = {
  feature?: string;
  requiredPlan?: 'research' | 'pro';
  message?: string;
};

const formatPrice = (plan: CloudMembershipPlan): string => {
  const cents = Number(plan.priceCents ?? 0);
  if (cents <= 0) return 'Free';
  return new Intl.NumberFormat('en-US', {
    style: 'currency',
    currency: plan.currency || 'USD',
    maximumFractionDigits: 0,
  }).format(cents / 100);
};

export function UpgradeDialog({
  context,
  plans,
  loading,
  onClose,
  onCheckout,
}: {
  context: UpgradeContext;
  plans: CloudMembershipPlan[];
  loading: boolean;
  onClose: () => void;
  onCheckout: (planCode: string) => void;
}) {
  const paidPlans = useMemo(
    () => plans.filter((plan) => plan.status !== 'archived' && Number(plan.priceCents ?? 0) > 0),
    [plans],
  );
  const [selectedPlanCode, setSelectedPlanCode] = useState<string>('');

  useEffect(() => {
    const recommended = paidPlans.find((plan) => plan.code === context.requiredPlan)
      ?? paidPlans.find((plan) => plan.code === 'research')
      ?? paidPlans[0];
    setSelectedPlanCode(recommended?.code ?? '');
  }, [context.requiredPlan, paidPlans]);

  const selected = paidPlans.find((plan) => plan.code === selectedPlanCode) ?? null;
  return (
    <div className={styles.overlay} role="presentation" onMouseDown={(event) => {
      if (event.target === event.currentTarget) onClose();
    }}>
      <section className={styles.dialog} role="dialog" aria-modal="true" aria-labelledby="upgrade-dialog-title">
        <div className={styles.header}>
          <div>
            <p className={styles.kicker}>Membership</p>
            <h2 id="upgrade-dialog-title">Unlock {context.feature || 'this capability'}</h2>
          </div>
          <button type="button" className={styles.close} onClick={onClose} aria-label="Close upgrade dialog">×</button>
        </div>
        <p className={styles.message}>{context.message || 'Choose a plan to continue. Your strategy and current work stay unchanged.'}</p>
        <div className={styles.planGrid}>
          {paidPlans.map((plan) => (
            <button
              type="button"
              key={plan.code}
              className={`${styles.planCard} ${plan.code === selectedPlanCode ? styles.planCardSelected : ''}`}
              onClick={() => setSelectedPlanCode(plan.code)}
              aria-pressed={plan.code === selectedPlanCode}
            >
              <span>{plan.name}</span>
              <strong>{formatPrice(plan)}<small>/ month</small></strong>
              <em>{String(plan.features?.summary || '')}</em>
              {plan.code === 'research' ? <i>1,000 credits · roughly 50 strategy drafts, 20 standard backtests, or 10 simulations</i> : null}
              {plan.code === 'pro' ? <i>3,000 credits · roughly 150 strategy drafts, 60 standard backtests, or 30 simulations</i> : null}
              {plan.code === 'research' ? <i>Includes local paper Runtime risk controls, exit rules, monitoring, and alerts.</i> : null}
              {plan.code === 'pro' ? <i>Includes PnL Calendar, strategy reports, Audit, and local Simulation.</i> : null}
            </button>
          ))}
        </div>
        <p className={styles.note}>Credits are consumed by the work you run. Actual usage depends on the strategy, history window and model tokens.</p>
        <div className={styles.actions}>
          <button type="button" className={styles.secondary} onClick={onClose}>Not now</button>
          <button type="button" className={styles.primary} disabled={!selected || loading} onClick={() => selected && onCheckout(selected.code)}>
            {loading ? 'Opening checkout…' : `Choose ${selected?.name || 'plan'}`}
          </button>
        </div>
      </section>
    </div>
  );
}

export function ChangePasswordDialog({
  onClose,
  onSubmit,
  loading,
}: {
  onClose: () => void;
  onSubmit: (currentPassword: string, newPassword: string) => void;
  loading: boolean;
}) {
  const [currentPassword, setCurrentPassword] = useState('');
  const [newPassword, setNewPassword] = useState('');
  const valid = currentPassword.length > 0 && newPassword.length >= 8;
  return (
    <div className={styles.overlay} role="presentation" onMouseDown={(event) => {
      if (event.target === event.currentTarget) onClose();
    }}>
      <form className={`${styles.dialog} ${styles.compact}`} onSubmit={(event) => {
        event.preventDefault();
        if (valid && !loading) onSubmit(currentPassword, newPassword);
      }} role="dialog" aria-modal="true" aria-labelledby="password-dialog-title">
        <div className={styles.header}>
          <div><p className={styles.kicker}>Account</p><h2 id="password-dialog-title">Reset password</h2></div>
          <button type="button" className={styles.close} onClick={onClose} aria-label="Close password dialog">×</button>
        </div>
        <label className={styles.field}>Current password<input autoComplete="current-password" type="password" value={currentPassword} onChange={(event) => setCurrentPassword(event.target.value)} /></label>
        <label className={styles.field}>New password<input autoComplete="new-password" type="password" minLength={8} value={newPassword} onChange={(event) => setNewPassword(event.target.value)} /></label>
        <p className={styles.note}>Use at least 8 characters. You will need to sign in again after changing it.</p>
        <div className={styles.actions}><button type="button" className={styles.secondary} onClick={onClose}>Cancel</button><button className={styles.primary} disabled={!valid || loading}>{loading ? 'Saving…' : 'Update password'}</button></div>
      </form>
    </div>
  );
}
