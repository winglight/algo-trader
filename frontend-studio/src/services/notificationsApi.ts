import { resolveApiUrl } from './config';
import { isAuthSessionFailure, redirectToCloudLogin } from './authRedirect';

export type NotificationItem = {
  id: string;
  title: string | null;
  message: string;
  level: 'info' | 'warning' | 'error';
  category: string;
  createdAt: string;
  read: boolean;
  readAt: string | null;
  metadata: Record<string, unknown>;
};

export type NotificationSettings = {
  telegram: { enabled: boolean; botToken: string; chatId: string };
  email: { enabled: boolean; address: string };
  modules: Record<string, { chrome: boolean; telegram: boolean; email: boolean }>;
  moduleDefinitions?: Record<string, string>;
};

type NotificationRecord = {
  id?: string | number | null;
  title?: string | null;
  message?: string | null;
  level?: string | null;
  category?: string | null;
  created_at?: string | null;
  read?: boolean | null;
  read_at?: string | null;
  metadata?: Record<string, unknown> | null;
};

type NotificationListResponse = {
  items?: NotificationRecord[];
  total?: number;
  unread?: number;
};

const normalizeLevel = (value: string | null | undefined): NotificationItem['level'] => {
  const normalized = value?.toLowerCase();
  if (normalized === 'error' || normalized === 'critical') return 'error';
  if (normalized === 'warning' || normalized === 'warn') return 'warning';
  return 'info';
};

export const mapNotificationRecord = (record: NotificationRecord): NotificationItem => ({
  id: String(record.id ?? `notification-${Date.now()}`),
  title: record.title ?? null,
  message: record.message ?? '',
  level: normalizeLevel(record.level),
  category: record.category ?? 'general',
  createdAt: record.created_at ?? new Date().toISOString(),
  read: Boolean(record.read),
  readAt: record.read_at ?? null,
  metadata: record.metadata ?? {}
});

const requestJson = async <T>(path: string, init?: RequestInit): Promise<T> => {
  const response = await fetch(resolveApiUrl(path), {
    ...init,
    credentials: init?.credentials ?? 'include',
    headers: {
      Accept: 'application/json',
      ...(init?.headers ?? {})
    }
  });
  if (!response.ok) {
    const text = await response.text();
    if (isAuthSessionFailure(response.status, text)) {
      redirectToCloudLogin();
    }
    throw new Error(`Notification request failed: ${response.status}`);
  }
  if (response.status === 204) {
    return undefined as T;
  }
  return await response.json() as T;
};

export const listNotifications = async (params: { limit?: number; offset?: number } = {}): Promise<{ items: NotificationItem[]; total: number; unread: number }> => {
  const limit = params.limit ?? 10;
  const offset = params.offset ?? 0;
  const payload = await requestJson<NotificationListResponse>(`/strategy-studio/notifications?limit=${encodeURIComponent(String(limit))}&offset=${encodeURIComponent(String(offset))}`);
  const items = (payload.items ?? []).map(mapNotificationRecord);
  return {
    items,
    total: payload.total ?? items.length,
    unread: payload.unread ?? items.filter((item) => !item.read).length
  };
};

export const acknowledgeNotification = async (id: string): Promise<NotificationItem> => {
  const payload = await requestJson<NotificationRecord>(`/strategy-studio/notifications/${encodeURIComponent(id)}/ack`, { method: 'POST' });
  return mapNotificationRecord(payload);
};

export const acknowledgeAllNotifications = async (): Promise<void> => {
  await requestJson('/strategy-studio/notifications/ack-all', { method: 'POST' });
};

export const deleteNotification = async (id: string): Promise<void> => {
  await requestJson(`/strategy-studio/notifications/${encodeURIComponent(id)}`, { method: 'DELETE' });
};

export const fetchNotificationSettings = async (): Promise<NotificationSettings> => {
  return await requestJson<NotificationSettings>('/strategy-studio/notifications/settings');
};

export const updateNotificationSettings = async (settings: NotificationSettings): Promise<NotificationSettings> => {
  return await requestJson<NotificationSettings>('/strategy-studio/notifications/settings', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(settings)
  });
};
