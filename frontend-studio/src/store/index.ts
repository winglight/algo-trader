import { configureStore } from '@reduxjs/toolkit';
import { studioShellReducer } from './studioShellSlice';
import { toastReducer } from './toastSlice';

export const store = configureStore({
  reducer: {
    studioShell: studioShellReducer,
    toast: toastReducer
  }
});

export type RootState = ReturnType<typeof store.getState>;
export type AppDispatch = typeof store.dispatch;
