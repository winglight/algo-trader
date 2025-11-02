import { lazy } from 'react';
import { useRoutes, RouteObject, Navigate } from 'react-router-dom';
import RouteError from '@components/layout/RouteError';
import DashboardPage from '@pages/DashboardPage';

const OrdersPage = lazy(() => import('@pages/OrdersPage'));
const RiskRulesPage = lazy(() => import('@pages/RiskRulesPage'));
const StrategiesPage = lazy(() => import('@pages/StrategiesPage'));
const OptimizerPlansPage = lazy(() => import('@pages/OptimizerPlansPage'));
const OptimizerPlanComparePage = lazy(() => import('@pages/OptimizerPlanComparePage'));
const OptimizerPlanDetailPage = lazy(() => import('@pages/OptimizerPlanDetailPage'));
const OptimizerPlanEditPage = lazy(() => import('@pages/OptimizerPlanEditPage'));
const SettingsPage = lazy(() => import('@pages/SettingsPage'));
const LogsPage = lazy(() => import('@pages/LogsPage'));
const DocumentationPage = lazy(() => import('@pages/DocumentationPage'));
const ModelOpsWorkbenchPage = lazy(() => import('@pages/ModelOpsWorkbench'));
const NewsWorkbenchPage = lazy(() => import('@pages/NewsWorkbench'));
const BacktestPage = lazy(() => import('@pages/BacktestPage'));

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
    path: '/optimizer',
    element: <Navigate to="/optimizer/plans" replace />,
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
    path: '/optimizer/plans',
    element: <OptimizerPlansPage />,
    errorElement: <RouteError />
  },
  {
    path: '/optimizer/compare',
    element: <OptimizerPlanComparePage />,
    errorElement: <RouteError />
  },
  {
    path: '/optimizer/plans/new',
    element: <OptimizerPlanEditPage />,
    errorElement: <RouteError />
  },
  {
    path: '/optimizer/plans/:planId/edit',
    element: <OptimizerPlanEditPage />,
    errorElement: <RouteError />
  },
  {
    path: '/optimizer/plans/:planId',
    element: <OptimizerPlanDetailPage />,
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
    path: '/docs',
    element: <DocumentationPage />,
    errorElement: <RouteError />
  }
  ,
  {
    path: '/backtest',
    element: <BacktestPage />,
    errorElement: <RouteError />
  }
];

const routes: RouteObject[] = [
  ...baseRoutes,
  ...testRoutes,
  {
    path: '*',
    element: <RouteError status={404} message="未找到页面" />
  }
];

export const appRoutes = routes;

export function useAppRoutes() {
  return useRoutes(routes);
}

export default useAppRoutes;
