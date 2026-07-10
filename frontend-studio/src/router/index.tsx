import { Navigate, useRoutes, type RouteObject } from 'react-router-dom';
import StudioWorkbenchPage from '@pages/StudioWorkbenchPage';

const routes: RouteObject[] = [
  {
    path: '/',
    element: <Navigate to="/workflows" replace />
  },
  {
    path: '/workflows',
    element: <StudioWorkbenchPage />
  },
  {
    path: '/workspace',
    element: <Navigate to="/workflows" replace />
  },
  {
    path: '/research',
    element: <StudioWorkbenchPage initialView="research" />
  },
  {
    path: '/backtests',
    element: <StudioWorkbenchPage initialView="backtests" />
  },
  {
    path: '/simulations',
    element: <StudioWorkbenchPage initialView="simulations" />
  },
  {
    path: '/agents',
    element: <StudioWorkbenchPage initialView="agents" />
  }
];

export function useAppRoutes() {
  return useRoutes(routes);
}
