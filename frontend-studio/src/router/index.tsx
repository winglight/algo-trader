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
  }
];

export function useAppRoutes() {
  return useRoutes(routes);
}
