import { useCallback } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import BacktestCreateModal from '../components/BacktestCreateModal';

export function BacktestCreatePage() {
  const navigate = useNavigate();
  const location = useLocation();
  const state = location.state as
    | {
        from?: string;
        strategyId?: string;
        symbol?: string;
      }
    | undefined;

  const handleClose = useCallback(() => {
    const fallback = state?.from && typeof state.from === 'string' ? state.from : '/backtest/overview';
    navigate(fallback, { replace: true });
  }, [navigate, state?.from]);

  return (
    <BacktestCreateModal
      open
      onClose={handleClose}
      initialStrategyId={state?.strategyId ?? null}
      initialSymbol={state?.symbol ?? null}
    />
  );
}

export default BacktestCreatePage;