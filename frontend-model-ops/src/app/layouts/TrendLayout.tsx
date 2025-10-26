import { Outlet } from 'react-router-dom';
import Sidebar from '../components/Sidebar';
import Breadcrumbs from '../components/Breadcrumbs';
import UserBar from '../components/UserBar';
import TrendNav from '../components/TrendNav';
import shellStyles from './AppShell.module.css';

function TrendLayout() {
  return (
    <div className={shellStyles.shell}>
      <Sidebar />
      <main className={shellStyles.main}>
        <header className={shellStyles.header}>
          <Breadcrumbs items={[{ label: 'Model Ops' }, { label: 'Trend Monitoring' }]} />
          <UserBar />
        </header>
        <div className={shellStyles.content}>
          <TrendNav />
          <Outlet />
        </div>
      </main>
    </div>
  );
}

export default TrendLayout;
