import { Suspense } from 'react';
import { useAppRoutes } from '@router';
import AppShell from '@components/layout/AppShell';
import LoadingIndicator from '@components/layout/LoadingIndicator';
import { useTranslation } from 'react-i18next';

function App() {
  const element = useAppRoutes();
  const { t } = useTranslation();

  return (
    <AppShell>
      <Suspense fallback={<LoadingIndicator message={t('common.loading_app')} />}> 
        {element}
      </Suspense>
    </AppShell>
  );
}

export default App;
