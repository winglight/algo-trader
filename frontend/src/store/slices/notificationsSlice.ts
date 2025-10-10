import { createSlice, PayloadAction } from '@reduxjs/toolkit';
import type { NotificationItem } from '@features/dashboard/types';
import { initializeDashboard } from '@store/thunks/initializeDashboard';

interface NotificationsState {
  items: NotificationItem[];
  unreadIds: string[];
}

const initialState: NotificationsState = {
  items: [],
  unreadIds: []
};

const sortByTimestampDesc = (a: NotificationItem, b: NotificationItem) =>
  new Date(b.timestamp).getTime() - new Date(a.timestamp).getTime();

const notificationsSlice = createSlice({
  name: 'notifications',
  initialState,
  reducers: {
    pushNotification(state, action: PayloadAction<NotificationItem>) {
      state.items = [action.payload, ...state.items].slice(0, 30);
      if (!state.unreadIds.includes(action.payload.id)) {
        state.unreadIds.unshift(action.payload.id);
      }
    },
    markNotificationRead(state, action: PayloadAction<string>) {
      state.unreadIds = state.unreadIds.filter((id) => id !== action.payload);
    },
    markAllNotificationsRead(state) {
      state.unreadIds = [];
    }
  },
  extraReducers: (builder) => {
    builder.addCase(initializeDashboard.fulfilled, (state, action) => {
      const notifications = [...action.payload.snapshot.notifications].sort(sortByTimestampDesc);
      state.items = notifications;
      state.unreadIds = notifications.map((item) => item.id);
    });
  }
});

export const { pushNotification, markNotificationRead, markAllNotificationsRead } =
  notificationsSlice.actions;

export default notificationsSlice.reducer;
