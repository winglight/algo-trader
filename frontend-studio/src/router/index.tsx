import { Navigate, useRoutes, type RouteObject } from 'react-router-dom';
import StudioWorkbenchPage from '@pages/StudioWorkbenchPage';
import StudioAccountHistoryPage from '@pages/StudioAccountHistoryPage';
import StudioFeedbackPage from '@pages/StudioFeedbackPage';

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
  },
  {
    path: '/account/billing',
    element: <StudioAccountHistoryPage kind="billing" />
  },
  {
    path: '/account/credits',
    element: <StudioAccountHistoryPage kind="credits" />
  },
  {
    path: '/account/runtime',
    element: <Navigate to="/workflows" replace />
  },
  {
    path: '/feedback',
    element: <StudioFeedbackPage />
  }
];

export function useAppRoutes() {
  return useRoutes(routes);
}
