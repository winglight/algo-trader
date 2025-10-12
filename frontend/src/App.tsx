import { Suspense } from 'react';
import { useAppRoutes } from '@router';
import AppShell from '@components/layout/AppShell';
import LoadingIndicator from '@components/layout/LoadingIndicator';
import AuthOverlay from '@components/auth/AuthOverlay';

function App() {
  const element = useAppRoutes();

  return (
    <AppShell>
      <AuthOverlay />
      <Suspense fallback={<LoadingIndicator message="加载界面..." />}>
        {element}
      </Suspense>
    </AppShell>
  );
}

export default App;
