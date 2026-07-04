import { useEffect, useState } from 'react';
import { useAppRoutes } from '@router';
import NotificationCenter from './components/NotificationCenter';
import ToastCenter from './components/ToastCenter';
import { exchangeStudioLaunchToken, getStudioLaunchToken } from './services/studioLaunch';

function App() {
  const [launchReady, setLaunchReady] = useState(() => !getStudioLaunchToken());
  const element = useAppRoutes();

  useEffect(() => {
    document.title = 'ATI Strategy Studio';
  }, []);

  useEffect(() => {
    const token = getStudioLaunchToken();
    if (!token) {
      setLaunchReady(true);
      return;
    }
    let cancelled = false;
    exchangeStudioLaunchToken(token)
      .then(() => {
        if (!cancelled) {
          setLaunchReady(true);
        }
      })
      .catch(() => {
        if (!cancelled) {
          setLaunchReady(true);
        }
      });
    return () => {
      cancelled = true;
    };
  }, []);

  if (!launchReady) {
    return null;
  }

  return (
    <>
      {element}
      <NotificationCenter />
      <ToastCenter position="top-right" />
    </>
  );
}

export default App;
