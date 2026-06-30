import { useEffect } from 'react';
import { useAppRoutes } from '@router';
import NotificationCenter from './components/NotificationCenter';
import ToastCenter from './components/ToastCenter';

function App() {
  const element = useAppRoutes();

  useEffect(() => {
    document.title = 'Strategy Studio Cloud';
  }, []);

  return (
    <>
      {element}
      <NotificationCenter />
      <ToastCenter position="top-right" />
    </>
  );
}

export default App;
