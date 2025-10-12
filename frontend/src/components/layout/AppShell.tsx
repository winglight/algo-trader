import { ReactNode, useState } from 'react';
import TopBar from './TopBar';
import styles from './AppShell.module.css';
import NotificationCenterModal from '../modals/NotificationCenterModal';
import LogsModal from '../modals/LogsModal';
import ConfigurationModal from '../modals/ConfigurationModal';

interface AppShellProps {
  children: ReactNode;
}

function AppShell({ children }: AppShellProps) {
  const [notificationsOpen, setNotificationsOpen] = useState(false);
  const [logsOpen, setLogsOpen] = useState(false);
  const [configurationOpen, setConfigurationOpen] = useState(false);

  return (
    <div className={styles.shell}>
      <TopBar
        onOpenNotifications={() => setNotificationsOpen(true)}
        onOpenLogs={() => setLogsOpen(true)}
        onOpenConfiguration={() => setConfigurationOpen(true)}
      />
      <main className={styles.main}>
        <div className={styles.mainInner}>{children}</div>
      </main>
      <div className={styles.modalLayer}>
        <NotificationCenterModal open={notificationsOpen} onClose={() => setNotificationsOpen(false)} />
        <LogsModal open={logsOpen} onClose={() => setLogsOpen(false)} />
        <ConfigurationModal open={configurationOpen} onClose={() => setConfigurationOpen(false)} />
      </div>
    </div>
  );
}

export default AppShell;
