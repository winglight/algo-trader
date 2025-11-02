import { Suspense } from 'react';
import { useAppRoutes } from '@router';

export function App() {
  const element = useAppRoutes();
  return (
    <Suspense fallback={<div>加载中…</div>}>
      {element}
    </Suspense>
  );
}

export default App;