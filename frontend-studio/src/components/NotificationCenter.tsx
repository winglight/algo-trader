import { useEffect, useMemo, useRef, useState } from 'react';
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
  return sortDesc([incoming, ...rest]).slice(0, 100);
};

export default function NotificationCenter() {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const [open, setOpen] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [items, setItems] = useState<NotificationItem[]>([]);
  const [settings, setSettings] = useState<NotificationSettings | null>(null);

  const unreadCount = useMemo(() => items.filter((item) => !item.read).length, [items]);

  const refresh = async () => {
    const snapshot = await listNotifications();
    setItems(sortDesc(snapshot.items));
  };

  const loadSettings = async () => {
    setSettings(await fetchNotificationSettings());
  };

  useEffect(() => {
    refresh().catch(() => undefined);
    loadSettings().catch(() => undefined);
    let subscription: WebSocketSubscription | null = null;
    subscription = subscribeWebSocket({
      name: 'studio-notifications',
      path: '/ws/events',
      onOpen: () => {
        subscription?.send({ action: 'subscribe', topics: ['notifications'] });
      },
      onMessage: (raw) => {
        try {
          const envelope = JSON.parse(raw) as Envelope;
          if (envelope.type !== 'event' || envelope.event !== 'notifications' || !envelope.payload) {
            return;
          }
          setItems((current) => mergeItem(current, mapNotificationRecord(envelope.payload as Record<string, unknown>)));
        } catch {
          // Ignore malformed realtime payloads.
        }
      }
    });
    return () => subscription?.dispose();
  }, []);

  useEffect(() => {
    if (!open) {
      return undefined;
    }
    const closeOnOutsidePointer = (event: PointerEvent) => {
      const target = event.target;
      if (target instanceof Node && containerRef.current?.contains(target)) {
        return;
      }
      setOpen(false);
    };
    document.addEventListener('pointerdown', closeOnOutsidePointer);
    return () => document.removeEventListener('pointerdown', closeOnOutsidePointer);
  }, [open]);

  const markRead = async (id: string) => {
    const updated = await acknowledgeNotification(id);
    setItems((current) => mergeItem(current, updated));
  };

  const markAllRead = async () => {
    await acknowledgeAllNotifications();
    setItems((current) => current.map((item) => ({ ...item, read: true })));
  };

  const remove = async (id: string) => {
    await deleteNotification(id);
    setItems((current) => current.filter((item) => item.id !== id));
  };

  const saveSettings = async (next: NotificationSettings) => {
    setSettings(await updateNotificationSettings(next));
  };

  return (
    <div className={styles.notificationCenter} ref={containerRef}>
      <button type="button" className={styles.bellButton} onClick={() => setOpen((value) => !value)} title="Notifications">
        !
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
              <button type="button" className={styles.actionButton} onClick={() => setSettingsOpen((value) => !value)}>Settings</button>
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
          <div className={styles.list}>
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
            )) : <div className={styles.empty}>No notifications</div>}
          </div>
          <div className={styles.panelFooter}>
            <button type="button" className={styles.actionButton} onClick={refresh}>Refresh</button>
          </div>
        </div>
      ) : null}
    </div>
  );
}
