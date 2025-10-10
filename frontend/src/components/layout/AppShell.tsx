import { ReactNode } from 'react';
import SideNavigation from '@components/navigation/SideNavigation';
import TopBar from './TopBar';
import styles from './AppShell.module.css';

interface AppShellProps {
  children: ReactNode;
}

function AppShell({ children }: AppShellProps) {
  return (
    <div className={styles.shell}>
      <TopBar />
      <div className={styles.body}>
        <aside className={styles.sidebarLeft}>
          <SideNavigation variant="left" />
        </aside>
        <main className={styles.content}>
          {children}
        </main>
        <aside className={styles.sidebarRight}>
          <SideNavigation variant="right" />
        </aside>
      </div>
    </div>
  );
}

export default AppShell;
