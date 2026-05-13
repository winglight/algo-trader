import { useEffect } from 'react';
import { useAppRoutes } from '@router';

function App() {
  const element = useAppRoutes();

  useEffect(() => {
    document.title = 'Strategy Studio Cloud';
  }, []);

  return element;
}

export default App;
