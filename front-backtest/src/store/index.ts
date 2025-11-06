import { configureStore } from '@reduxjs/toolkit';
import authReducer from './slices/authSlice';
import backtestReducer from './slices/backtestSlice';
import strategyReducer from './slices/strategySlice';
import marketDataReducer from './slices/marketDataSlice';

export const store = configureStore({
  reducer: {
    auth: authReducer,
    backtest: backtestReducer,
    strategy: strategyReducer,
    marketData: marketDataReducer
  }
});

export type RootState = ReturnType<typeof store.getState>;
export type AppDispatch = typeof store.dispatch;
export type AppStore = typeof store;