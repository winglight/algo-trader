import { Navigate, useRoutes, type RouteObject } from 'react-router-dom';
import StudioWorkbenchPage from '@pages/StudioWorkbenchPage';
import StudioBacktestsPage from '@pages/StudioBacktestsPage';

const routes: RouteObject[] = [
  {
    path: '/',
    element: <Navigate to="/workspace" replace />
  },
  {
    path: '/workspace',
    element: <StudioWorkbenchPage />
  },
  {
    path: '/backtests',
    element: <StudioBacktestsPage />
  }
];

export function useAppRoutes() {
  return useRoutes(routes);
}
