import { Navigate, useRoutes, type RouteObject } from 'react-router-dom';
import StudioWorkbenchPage from '@pages/StudioWorkbenchPage';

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
    path: '/research',
    element: <StudioWorkbenchPage initialView="research" />
  },
  {
    path: '/backtests',
    element: <Navigate to="/workspace" replace />
  },
  {
    path: '/simulations',
    element: <Navigate to="/workspace" replace />
  }
];

export function useAppRoutes() {
  return useRoutes(routes);
}
