import { Outlet } from 'react-router-dom';
import Sidebar from '../components/Sidebar';
import Breadcrumbs from '../components/Breadcrumbs';
import UserBar from '../components/UserBar';
import NewsLlmTradeNav from '../routes/news-llm-trade/NewsLlmTradeNav';
import shellStyles from './AppShell.module.css';

function NewsLlmTradeLayout() {
  return (
    <div className={shellStyles.shell}>
      <Sidebar />
      <main className={shellStyles.main}>
        <header className={shellStyles.header}>
          <Breadcrumbs items={[{ label: 'Model Ops' }, { label: 'News LLM Trade' }]} />
          <UserBar />
        </header>
        <div className={shellStyles.content}>
          <NewsLlmTradeNav />
          <Outlet />
        </div>
      </main>
    </div>
  );
}

export default NewsLlmTradeLayout;
