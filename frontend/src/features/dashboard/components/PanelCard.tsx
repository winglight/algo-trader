import { ReactNode } from 'react';
import styles from './PanelCard.module.css';

interface PanelAction {
  label: string;
  onClick?: () => void;
}

interface PanelBadge {
  label: string;
}

interface PanelCardProps {
  title: string;
  subtitle?: string;
  actions?: PanelAction[];
  badges?: PanelBadge[];
  children: ReactNode;
}

function PanelCard({
  title,
  subtitle,
  actions,
  badges,
  children
}: PanelCardProps) {
  return (
    <section className={styles.card}>
      <div className={styles.header}>
        <div className={styles.titleGroup}>
          <div className={styles.title}>{title}</div>
          {subtitle ? <div className={styles.subtitle}>{subtitle}</div> : null}
        </div>
        {actions?.length ? (
          <div className={styles.actions}>
            {actions.map((action) => (
              <button
                key={action.label}
                type="button"
                className={styles.actionButton}
                onClick={action.onClick}
              >
                {action.label}
              </button>
            ))}
          </div>
        ) : null}
      </div>
      {badges?.length ? (
        <div className={styles.badgeRow}>
          {badges.map((badge) => (
            <span key={badge.label} className={styles.badge}>
              {badge.label}
            </span>
          ))}
        </div>
      ) : null}
      <div className={styles.content}>{children}</div>
    </section>
  );
}

export default PanelCard;
