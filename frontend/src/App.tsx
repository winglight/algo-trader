import { Suspense, useEffect } from 'react';
import { useAppRoutes } from '@router';
import AppShell from '@components/layout/AppShell';
import LoadingIndicator from '@components/layout/LoadingIndicator';
import { useTranslation } from 'react-i18next';
import AnalyticsTracker from '@components/AnalyticsTracker';
import { initGA } from './utils/analytics';

function App() {
  const element = useAppRoutes();
  const { t } = useTranslation();

  useEffect(() => {
    initGA();
  }, []);

  return (
    <AppShell>
      <AnalyticsTracker />
      <Suspense fallback={<LoadingIndicator message={t('common.loading_app')} />}> 
        {element}
      </Suspense>
    </AppShell>
  );
}

export default App;
