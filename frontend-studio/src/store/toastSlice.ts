import { createSlice, PayloadAction } from '@reduxjs/toolkit';

export type ToastVariant = 'success' | 'error' | 'info' | 'warning';

export interface ToastDebugPayload {
  page?: string;
  action?: string;
  expected?: string;
  result?: string;
  request?: string;
  response?: string;
  console?: string;
  backendTrace?: string;
}

export interface ToastItem {
  id: string;
  message: string;
  variant: ToastVariant;
  duration?: number;
  title?: string;
  statusCode?: number;
  debug?: ToastDebugPayload;
}

interface ToastPayload extends ToastItem {
  preventDuplicates?: boolean;
}

interface ToastState {
  items: ToastItem[];
}

const initialState: ToastState = {
  items: []
};

const DEFAULT_DURATION = 5000;

const toastSlice = createSlice({
  name: 'toast',
  initialState,
  reducers: {
    addToast: {
      reducer(state, action: PayloadAction<ToastPayload>) {
        const { preventDuplicates, ...toast } = action.payload;
        if (
          preventDuplicates &&
          state.items.some((item) => item.message === toast.message && item.variant === toast.variant)
        ) {
          return;
        }
        state.items.push(toast);
      },
      prepare(payload: {
        message: string;
        variant?: ToastVariant;
        duration?: number;
        preventDuplicates?: boolean;
        title?: string;
        statusCode?: number;
        debug?: ToastDebugPayload;
      }) {
        return {
          payload: {
            id: `${Date.now()}-${Math.random().toString(16).slice(2)}`,
            message: payload.message,
            variant: payload.variant ?? 'info',
            duration: payload.duration ?? DEFAULT_DURATION,
            preventDuplicates: payload.preventDuplicates ?? false,
            title: payload.title,
            statusCode: payload.statusCode,
            debug: payload.debug
          }
        };
      }
    },
    removeToast(state, action: PayloadAction<string>) {
      state.items = state.items.filter((item) => item.id !== action.payload);
    },
    clearToasts(state) {
      state.items = [];
    }
  }
});

export const { addToast, removeToast, clearToasts } = toastSlice.actions;
export const toastReducer = toastSlice.reducer;
