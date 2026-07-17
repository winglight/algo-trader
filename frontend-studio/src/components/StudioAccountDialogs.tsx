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

const numberValue = (value: unknown, fallback = 0) => {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : fallback;
};

const historyLabel = (days: number) => days >= 365
  ? `${Math.round(days / 365)}-year validation window`
  : `${Math.max(1, Math.round(days / 30.5))}-month validation window`;

const planBenefits = (plan: CloudMembershipPlan): string[] => {
  const entitlements = plan.entitlements || {};
  const credits = numberValue(entitlements['credits.monthly_included']);
  const environments = numberValue(entitlements['local_environment.max_count']);
  return [
    `${numberValue(entitlements['studio.workflow.max_count'])} strategies`,
    `${numberValue(entitlements['studio.results.retention_days'])}-day result retention`,
    historyLabel(numberValue(entitlements['studio.backtest.max_history_days'])),
    credits > 0 ? `${credits.toLocaleString()} included credits / month` : '',
    entitlements['studio.ai.subscription_required'] === false ? 'Ongoing AI creation, changes and assessment' : '',
    entitlements['local_trading.enabled'] ? `${environments} local paper Runtime environment${environments === 1 ? '' : 's'}` : '',
    entitlements['local_trading.risk.enabled'] ? 'Risk controls, exit rules, monitoring and alerts' : '',
    entitlements['local_trading.reports.enabled'] ? 'PnL Calendar, reports, Audit and local Simulation' : '',
  ].filter(Boolean).filter((item) => !item.startsWith('0 '));
};

const creditEstimate = (plan: CloudMembershipPlan): string => {
  const entitlements = plan.entitlements || {};
  const credits = numberValue(entitlements['credits.monthly_included']);
  if (!credits) return '';
  const items = [
    { label: 'strategy drafts', cost: numberValue(entitlements['credit_cost.idea_research']) },
    { label: 'standard backtests', cost: numberValue(entitlements['credit_cost.backtest']) },
    { label: 'simulations', cost: numberValue(entitlements['credit_cost.simulation']) },
    { label: 'short AI requests', cost: numberValue(entitlements['credit_cost.llm_call']) },
  ].filter((item) => item.cost > 0).map(({ label, cost }) => `~${Math.floor(credits / cost)} ${label}`);
  return items.join(' · ');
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
              {planBenefits(plan).map((benefit) => <i key={benefit}>✓ {benefit}</i>)}
              {creditEstimate(plan) ? <i>{creditEstimate(plan)}</i> : null}
            </button>
          ))}
        </div>
        <p className={styles.note}>Approximate workloads use the current platform cost model. Actual usage depends on the strategy, history window, concurrency and model tokens; the task estimate is shown before submission.</p>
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
