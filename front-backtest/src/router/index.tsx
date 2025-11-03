import { Navigate, useRoutes } from 'react-router-dom';
import BacktestLayout from '@features/backtest/pages/BacktestLayout';
import BacktestNewRunPage from '@features/backtest/pages/BacktestNewRunPage';
import BacktestOverviewPage from '@features/backtest/pages/BacktestOverviewPage';
import BacktestRunDetailPage from '@features/backtest/pages/BacktestRunDetailPage';
import BacktestRunResultsPage from '@features/backtest/pages/BacktestRunResultsPage';

export function useAppRoutes() {
  return useRoutes([
    { path: '/', element: <Navigate to="/backtest" replace /> },
    {
      path: '/backtest',
      element: <BacktestLayout />,
      children: [
        { index: true, element: <Navigate to="overview" replace /> },
        { path: 'overview', element: <BacktestOverviewPage /> },
        { path: 'new', element: <BacktestNewRunPage /> },
        { path: 'runs/:runId', element: <BacktestRunDetailPage /> },
        { path: 'runs/:runId/results', element: <BacktestRunResultsPage /> },
        { path: '*', element: <Navigate to="overview" replace /> }
      ]
    },
    { path: '*', element: <Navigate to="/backtest" replace /> }
  ]);
}

export default useAppRoutes;