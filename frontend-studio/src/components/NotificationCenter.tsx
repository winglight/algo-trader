import { useEffect, useRef, useState } from 'react';
import {
  acknowledgeAllNotifications,
  acknowledgeNotification,
  deleteNotification,
  fetchNotificationSettings,
  listNotifications,
  mapNotificationRecord,
  updateNotificationSettings,
  type NotificationSettings,
  type NotificationItem
} from '@services/notificationsApi';
import { subscribeWebSocket, type WebSocketSubscription } from '@services/websocketHub';
import styles from './NotificationCenter.module.css';

type Envelope = {
  type?: string;
  event?: string;
  payload?: unknown;
};

const sortDesc = (items: NotificationItem[]) =>
  [...items].sort((a, b) => Date.parse(b.createdAt) - Date.parse(a.createdAt));

const mergeItem = (items: NotificationItem[], incoming: NotificationItem) => {
  const rest = items.filter((item) => item.id !== incoming.id);
  return sortDesc([incoming, ...rest]);
};

const PAGE_SIZE = 10;

export default function NotificationCenter() {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const [open, setOpen] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [items, setItems] = useState<NotificationItem[]>([]);
  const [total, setTotal] = useState(0);
  const [unreadTotal, setUnreadTotal] = useState(0);
  const [loadingNotifications, setLoadingNotifications] = useState(false);
  const [loadedNotificationsOnce, setLoadedNotificationsOnce] = useState(false);
  const [loadingSettings, setLoadingSettings] = useState(false);
  const [settings, setSettings] = useState<NotificationSettings | null>(null);

  const unreadCount = unreadTotal || items.filter((item) => !item.read).length;
  const hasMore = items.length < total;

  const loadNotificationsPage = async (offset = 0) => {
    if (loadingNotifications) {
      return;
    }
    setLoadingNotifications(true);
    try {
      const snapshot = await listNotifications({ limit: PAGE_SIZE, offset });
      setItems((current) => (offset === 0 ? sortDesc(snapshot.items) : sortDesc([...current, ...snapshot.items])));
      setTotal(snapshot.total);
      setUnreadTotal(snapshot.unread);
      setLoadedNotificationsOnce(true);
    } finally {
      setLoadingNotifications(false);
    }
  };

  const loadSettings = async () => {
    if (settings || loadingSettings) {
      return;
    }
    setLoadingSettings(true);
    try {
      setSettings(await fetchNotificationSettings());
    } finally {
      setLoadingSettings(false);
    }
  };

  useEffect(() => {
    let subscription: WebSocketSubscription | null = null;
    subscription = subscribeWebSocket({
      name: 'studio-notifications',
      path: '/strategy-studio/ws/events',
      onOpen: () => {
        subscription?.send({ action: 'subscribe', topics: ['notifications'] });
      },
      onMessage: (raw) => {
        try {
          const envelope = JSON.parse(raw) as Envelope;
          if (envelope.type !== 'event' || envelope.event !== 'notifications' || !envelope.payload) {
            return;
          }
          const incoming = mapNotificationRecord(envelope.payload as Record<string, unknown>);
          setItems((current) => mergeItem(current, incoming).slice(0, Math.max(current.length, PAGE_SIZE)));
          setTotal((current) => current + 1);
          setUnreadTotal((current) => current + (incoming.read ? 0 : 1));
        } catch {
          // Ignore malformed realtime payloads.
        }
      }
    });
    return () => subscription?.dispose();
  }, []);

  useEffect(() => {
    if (!open || loadedNotificationsOnce) {
      return;
    }
    loadNotificationsPage(0).catch(() => undefined);
  }, [loadedNotificationsOnce, open]);

  useEffect(() => {
    if (!open) {
      return undefined;
    }
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        setOpen(false);
      }
    };
    const closeOnOutsidePointer = (event: PointerEvent) => {
      const target = event.target;
      if (target instanceof Node && containerRef.current?.contains(target)) {
        return;
      }
      setOpen(false);
    };
    document.addEventListener('keydown', closeOnEscape);
    document.addEventListener('pointerdown', closeOnOutsidePointer);
    return () => {
      document.removeEventListener('keydown', closeOnEscape);
      document.removeEventListener('pointerdown', closeOnOutsidePointer);
    };
  }, [open]);

  const markRead = async (id: string) => {
    const updated = await acknowledgeNotification(id);
    setItems((current) => mergeItem(current, updated));
    setUnreadTotal((current) => Math.max(0, current - 1));
  };

  const markAllRead = async () => {
    await acknowledgeAllNotifications();
    setItems((current) => current.map((item) => ({ ...item, read: true })));
    setUnreadTotal(0);
  };

  const remove = async (id: string) => {
    await deleteNotification(id);
    setItems((current) => current.filter((item) => item.id !== id));
    setTotal((current) => Math.max(0, current - 1));
  };

  const saveSettings = async (next: NotificationSettings) => {
    setSettings(await updateNotificationSettings(next));
  };

  return (
    <div className={styles.notificationCenter} ref={containerRef}>
      <button type="button" className={styles.bellButton} onClick={() => setOpen((value) => !value)} title="Notifications">
        <svg viewBox="0 0 24 24" aria-hidden="true">
          <path
            d="M12 4a4 4 0 0 0-4 4v2.1c0 .7-.2 1.38-.58 1.97L6.2 14.1c-.42.66.05 1.53.83 1.53h9.94c.78 0 1.25-.87.83-1.53l-1.22-2.03A3.75 3.75 0 0 1 16 10.1V8a4 4 0 0 0-4-4Zm0 16a2.5 2.5 0 0 1-2.45-2h4.9A2.5 2.5 0 0 1 12 20Z"
            fill="currentColor"
          />
        </svg>
        {unreadCount > 0 ? <span className={styles.badge}>{unreadCount > 99 ? '99+' : unreadCount}</span> : null}
      </button>
      {open ? (
        <div className={styles.panel}>
          <div className={styles.panelHeader}>
            <div>
              <div className={styles.panelTitle}>Notifications</div>
              <div className={styles.panelSub}>{unreadCount} unread</div>
            </div>
            <div className={styles.headerActions}>
              <button
                type="button"
                className={styles.actionButton}
                onClick={() => {
                  setSettingsOpen((value) => {
                    const next = !value;
                    if (next) {
                      loadSettings().catch(() => undefined);
                    }
                    return next;
                  });
                }}
              >
                Settings
              </button>
              <button type="button" className={styles.actionButton} onClick={markAllRead}>Mark all read</button>
            </div>
          </div>
          {settingsOpen && settings ? (
            <div className={styles.settingsPanel}>
              <label><input type="checkbox" checked={settings.telegram.enabled} onChange={(event) => saveSettings({ ...settings, telegram: { ...settings.telegram, enabled: event.target.checked } })} /> Telegram</label>
              <input value={settings.telegram.botToken} onChange={(event) => setSettings({ ...settings, telegram: { ...settings.telegram, botToken: event.target.value } })} placeholder="Bot Token" />
              <input value={settings.telegram.chatId} onChange={(event) => setSettings({ ...settings, telegram: { ...settings.telegram, chatId: event.target.value } })} placeholder="Chat ID" />
              <label><input type="checkbox" checked={settings.email.enabled} onChange={(event) => saveSettings({ ...settings, email: { ...settings.email, enabled: event.target.checked } })} /> Email</label>
              <input value={settings.email.address} onChange={(event) => setSettings({ ...settings, email: { ...settings.email, address: event.target.value } })} placeholder="Email address" />
              <div className={styles.moduleList}>
                {Object.entries(settings.moduleDefinitions ?? {}).map(([key, label]) => {
                  const prefs = settings.modules[key] ?? { chrome: true, telegram: false, email: false };
                  const updatePrefs = (patch: Partial<typeof prefs>) => setSettings({
                    ...settings,
                    modules: { ...settings.modules, [key]: { ...prefs, ...patch } }
                  });
                  return (
                    <div className={styles.moduleRow} key={key}>
                      <span>{label}</span>
                      <label><input type="checkbox" checked={prefs.chrome} onChange={(event) => updatePrefs({ chrome: event.target.checked })} /> Page</label>
                      <label><input type="checkbox" checked={prefs.telegram} onChange={(event) => updatePrefs({ telegram: event.target.checked })} /> Telegram</label>
                      <label><input type="checkbox" checked={prefs.email} onChange={(event) => updatePrefs({ email: event.target.checked })} /> Email</label>
                    </div>
                  );
                })}
              </div>
              <button type="button" className={styles.actionButton} onClick={() => saveSettings(settings)}>Save settings</button>
            </div>
          ) : null}
          {settingsOpen && !settings && loadingSettings ? <div className={styles.empty}>Loading settings...</div> : null}
          <div
            className={styles.list}
            onScroll={(event) => {
              const target = event.currentTarget;
              if (target.scrollTop + target.clientHeight >= target.scrollHeight - 24 && hasMore && !loadingNotifications) {
                loadNotificationsPage(items.length).catch(() => undefined);
              }
            }}
          >
            {items.length ? items.map((item) => (
              <div key={item.id} className={`${styles.item} ${!item.read ? styles.itemUnread : ''}`}>
                <div className={styles.itemTop}>
                  <div className={styles.itemTitle}>{item.title || item.category}</div>
                  <div className={`${styles.level} ${styles[item.level]}`}>{item.level}</div>
                </div>
                <div className={styles.message}>{item.message}</div>
                <div className={styles.time}>{new Date(item.createdAt).toLocaleString()}</div>
                <div className={styles.itemActions}>
                  {!item.read ? <button type="button" className={styles.actionButton} onClick={() => markRead(item.id)}>Mark read</button> : null}
                  <button type="button" className={styles.actionButton} onClick={() => remove(item.id)}>Delete</button>
                </div>
              </div>
            )) : <div className={styles.empty}>{loadingNotifications ? 'Loading notifications...' : 'No notifications'}</div>}
            {items.length && loadingNotifications ? <div className={styles.empty}>Loading more...</div> : null}
          </div>
          <div className={styles.panelFooter}>
            <span className={styles.panelSub}>{items.length}/{total}</span>
            <button type="button" className={styles.actionButton} onClick={() => loadNotificationsPage(0)}>Refresh</button>
          </div>
        </div>
      ) : null}
    </div>
  );
}
