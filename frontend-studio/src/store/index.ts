import { configureStore } from '@reduxjs/toolkit';
import { studioShellReducer } from './studioShellSlice';

export const store = configureStore({
  reducer: {
    studioShell: studioShellReducer
  }
});

export type RootState = ReturnType<typeof store.getState>;
export type AppDispatch = typeof store.dispatch;
