import '../../../tests/domShim';

import React from 'react';
import { Provider } from 'react-redux';
import { configureStore } from '@reduxjs/toolkit';
import { cleanup, render, screen } from '@testing-library/react';
import StrategyDetailPanel from './StrategyDetailPanel';
import strategiesReducer, { selectStrategy, setStrategies } from '@store/slices/strategiesSlice';
import authReducer from '@store/slices/authSlice';
import { loadStrategyDetail } from '@store/thunks/strategies';
import type {
  StrategyDetailSummary,
  StrategyItem,
  StrategyRiskSettings,
  StrategyRuntimeDetail
} from '@features/dashboard/types';

const assert = (condition: unknown, message: string): asserts condition => {
  if (!condition) {
    throw new Error(message);
  }
};

const buildStore = () =>
  configureStore({
    reducer: {
      strategies: strategiesReducer,
      auth: authReducer
    }
  });

const baseExitConfig = [
  { name: 'exit_mode', value: 'fixed_rr' },
  { name: 'risk_amount', value: 100 },
  { name: 'rr_ratio', value: 2 }
];

const riskDefaults: StrategyRiskSettings = {
  strategyId: '',
  forbidPyramiding: false,
  notifyOnBreach: false
};

const baseStrategy: StrategyItem = {
  id: 'runtime-targets',
  name: 'Runtime Targets',
  symbol: 'ES',
  status: 'running',
  mode: 'paper',
  returnRate: 0,
  triggerCount: 0,
  lastTriggeredAt: null,
  description: 'Strategy using runtime positions',
  schedule: null,
  parameters: [],
  dataSource: 'market-data:push',
  strategyOrigin: 'internal',
  isKlineStrategy: false
};

const buildDetail = (exitConfig = baseExitConfig): StrategyDetailSummary => ({
  id: baseStrategy.id,
  name: baseStrategy.name,
  strategyType: 'dom',
  dataSource: 'market-data:push',
  description: baseStrategy.description,
  primarySymbol: baseStrategy.symbol,
  schedule: null,
  exit_config: exitConfig,
  parameters: {},
  parameterDefinitions: []
});

const renderPanelWithRuntime = (runtime: StrategyRuntimeDetail) => {
  const store = buildStore();
  const detail = buildDetail();
  const risk: StrategyRiskSettings = { ...riskDefaults, strategyId: baseStrategy.id };
  store.dispatch(setStrategies([baseStrategy]));
  store.dispatch(selectStrategy(baseStrategy.id));
  store.dispatch({
    type: loadStrategyDetail.fulfilled.type,
    payload: { id: baseStrategy.id, detail, runtime, risk }
  });

  render(
    <Provider store={store}>
      <StrategyDetailPanel
        strategy={store.getState().strategies.items[0] ?? null}
        metrics={null}
        performance={null}
        fallbackMode={store.getState().strategies.fallbackMode}
      />
    </Provider>
  );
};

(async () => {
  try {
    renderPanelWithRuntime({
      strategyId: baseStrategy.id,
      status: { active: true, enabled: true },
      snapshot: {
        summary: {
          position_side: 'long',
          position_size: 2,
          avg_entry_price: 1500
        }
      },
      triggerCount: 0,
      lastTriggeredAt: null
    });

    assert(screen.getByText('Stop Loss Price'), 'should render stop loss label');
    assert(screen.getByText('$1,450.00'), 'should compute stop loss from runtime position');
    assert(screen.getByText('Take Profit Price'), 'should render take profit label');
    assert(screen.getByText('$1,600.00'), 'should compute take profit from runtime position');

    cleanup();

    renderPanelWithRuntime({
      strategyId: baseStrategy.id,
      status: { active: true, enabled: true },
      snapshot: {
        summary: {
          position_side: 'short',
          position_size: -4,
          average_price: 2000
        }
      },
      triggerCount: 0,
      lastTriggeredAt: null
    });

    assert(screen.getByText('$2,025.00'), 'should move stop loss above entry for shorts');
    assert(screen.getByText('$1,950.00'), 'should move take profit below entry for shorts');
  } finally {
    cleanup();
  }
})();

