import { useEffect } from 'react';
import { useAppRoutes } from '@router';
import ToastCenter from './components/ToastCenter';

function App() {
  const element = useAppRoutes();

  useEffect(() => {
    document.title = 'Strategy Studio Cloud';
  }, []);

  return (
    <>
      {element}
      <ToastCenter position="top-right" />
    </>
  );
}

export default App;
