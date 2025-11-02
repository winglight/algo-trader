import { configureStore } from '@reduxjs/toolkit';
import authReducer from './slices/authSlice';
import backtestReducer from './slices/backtestSlice';

export const store = configureStore({
  reducer: {
    auth: authReducer,
    backtest: backtestReducer
  }
});

export type RootState = ReturnType<typeof store.getState>;
export type AppDispatch = typeof store.dispatch;
export type AppStore = typeof store;