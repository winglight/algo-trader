import { NavLink } from 'react-router-dom';
import clsx from 'clsx';
import styles from './TrendNav.module.css';

interface TrendNavLink {
  to: string;
  label: string;
  description: string;
}

const links: TrendNavLink[] = [
  { to: '/trend', label: 'Overview', description: 'Snapshot of jobs and registry' },
  { to: '/trend/datasets', label: 'Datasets', description: 'Manage cached splits and features' },
  { to: '/trend/jobs/new', label: 'Job Wizard', description: 'Create training or optimisation jobs' },
  { to: '/trend/templates', label: 'Templates', description: 'Manage compute resource profiles' },
  { to: '/trend/experiments', label: 'Experiments', description: 'Monitor live experiment stages' },
  { to: '/trend/models', label: 'Models', description: 'Compare and activate versions' },
  { to: '/trend/models/list', label: 'Model Ledger', description: 'Stage runs, metrics, and online status' },
  { to: '/trend/observability', label: 'Observability', description: 'Metrics and artefacts' }
];

function TrendNav() {
  return (
    <nav className={styles.nav} aria-label="Trend monitoring sub-navigation">
      {links.map((link) => (
        <NavLink
          key={link.to}
          to={link.to}
          end={link.to === '/trend'}
          className={({ isActive }) =>
            clsx(styles.link, isActive && styles.active)
          }
        >
          <span className={styles.label}>{link.label}</span>
          <span className={styles.description}>{link.description}</span>
        </NavLink>
      ))}
    </nav>
  );
}

export default TrendNav;
