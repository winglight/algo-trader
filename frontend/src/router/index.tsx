import { lazy } from 'react';
import { useRoutes, RouteObject } from 'react-router-dom';
import RouteError from '@components/layout/RouteError';
import DashboardPage from '@pages/DashboardPage';

const OrdersPage = lazy(() => import('@pages/OrdersPage'));
const RiskRulesPage = lazy(() => import('@pages/RiskRulesPage'));
const StrategiesPage = lazy(() => import('@pages/StrategiesPage'));
const SettingsPage = lazy(() => import('@pages/SettingsPage'));
const LogsPage = lazy(() => import('@pages/LogsPage'));
const DocumentationPage = lazy(() => import('@pages/DocumentationPage'));
const PnLCalendarPage = lazy(() => import('@pages/pnl-calendar'));
const ModelOpsWorkbenchPage = lazy(() => import('@pages/ModelOpsWorkbench'));
const NewsWorkbenchPage = lazy(() => import('@pages/NewsWorkbench'));

const enableTestRoutes = import.meta.env.DEV || import.meta.env.VITE_ENABLE_TEST_ROUTES === 'true';

const testRoutes: RouteObject[] = [];

if (enableTestRoutes) {
  const StrategyDetailE2EPage = lazy(() => import('@pages/__tests__/StrategyDetailE2EPage'));
  testRoutes.push({
    path: '/__test__/strategy-detail',
    element: <StrategyDetailE2EPage />,
    errorElement: <RouteError />
  });
}

const baseRoutes: RouteObject[] = [
  {
    path: '/',
    element: <DashboardPage />,
    errorElement: <RouteError />
  },
  {
    path: '/orders',
    element: <OrdersPage />,
    errorElement: <RouteError />
  },
  {
    path: '/risk-rules',
    element: <RiskRulesPage />,
    errorElement: <RouteError />
  },
  {
    path: '/strategies',
    element: <StrategiesPage />,
    errorElement: <RouteError />
  },
  {
    path: '/model-ops',
    element: <ModelOpsWorkbenchPage />,
    errorElement: <RouteError />
  },
  {
    path: '/news-workbench',
    element: <NewsWorkbenchPage />,
    errorElement: <RouteError />
  },
  {
    path: '/settings',
    element: <SettingsPage />,
    errorElement: <RouteError />
  },
  {
    path: '/logs',
    element: <LogsPage />,
    errorElement: <RouteError />
  },
  {
    path: '/pnl-calendar',
    element: <PnLCalendarPage />,
    errorElement: <RouteError />
  },
  {
    path: '/docs',
    element: <DocumentationPage />,
    errorElement: <RouteError />
  }
  
];

const routes: RouteObject[] = [
  ...baseRoutes,
  ...testRoutes,
  {
    path: '*',
    element: <RouteError status={404} />
  }
];

export const appRoutes = routes;

export function useAppRoutes() {
  return useRoutes(routes);
}

export default useAppRoutes;
