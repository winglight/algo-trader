import { Navigate, useRoutes } from 'react-router-dom';
import BacktestDashboard from '@features/backtest/BacktestDashboard';

export function useAppRoutes() {
  return useRoutes([
    { path: '/', element: <Navigate to="/backtest" replace /> },
    { path: '/backtest', element: <BacktestDashboard /> },
    { path: '*', element: <Navigate to="/backtest" replace /> }
  ]);
}

export default useAppRoutes;