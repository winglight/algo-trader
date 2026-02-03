import { NavLink } from 'react-router-dom';
import clsx from 'clsx';
import styles from './Sidebar.module.css';

interface SidebarLink {
  to: string;
  label: string;
}

const links: SidebarLink[] = [
  { to: '/trend', label: 'Trend Monitoring' },
  { to: '/news', label: 'News Intelligence' },
  { to: '/news-llm-trade', label: 'News LLM Trade' }
];

function Sidebar() {
  return (
    <aside className={styles.sidebar}>
      <div className={styles.brand}>Model Ops</div>
      <nav className={styles.nav}>
        {links.map((link) => (
          <NavLink
            key={link.to}
            to={link.to}
            className={({ isActive }) => clsx(styles.link, isActive && styles.active)}
          >
            {link.label}
          </NavLink>
        ))}
      </nav>
    </aside>
  );
}

export default Sidebar;
