import { createSlice, PayloadAction } from '@reduxjs/toolkit';
import type { OrderItem } from '@features/dashboard/types';
import { initializeDashboard } from '@store/thunks/initializeDashboard';

type RequestStatus = 'idle' | 'loading' | 'succeeded' | 'failed';

interface OrdersState {
  items: OrderItem[];
  status: RequestStatus;
  error?: string;
}

const initialState: OrdersState = {
  items: [],
  status: 'idle'
};

const ordersSlice = createSlice({
  name: 'orders',
  initialState,
  reducers: {
    upsertOrder(state, action: PayloadAction<OrderItem>) {
      const index = state.items.findIndex((order) => order.id === action.payload.id);
      if (index === -1) {
        state.items.unshift(action.payload);
        return;
      }
      state.items[index] = { ...state.items[index], ...action.payload };
    },
    updateOrder(state, action: PayloadAction<{ id: string; changes: Partial<OrderItem> }>) {
      const index = state.items.findIndex((order) => order.id === action.payload.id);
      if (index === -1) {
        return;
      }
      state.items[index] = { ...state.items[index], ...action.payload.changes };
    },
    removeOrder(state, action: PayloadAction<string>) {
      state.items = state.items.filter((order) => order.id !== action.payload);
    }
  },
  extraReducers: (builder) => {
    builder
      .addCase(initializeDashboard.pending, (state) => {
        state.status = 'loading';
        state.error = undefined;
      })
      .addCase(initializeDashboard.fulfilled, (state, action) => {
        state.status = 'succeeded';
        state.items = action.payload.snapshot.orders;
      })
      .addCase(initializeDashboard.rejected, (state, action) => {
        state.status = 'failed';
        state.error = action.error.message;
      });
  }
});

export const { upsertOrder, updateOrder, removeOrder } = ordersSlice.actions;

export default ordersSlice.reducer;
