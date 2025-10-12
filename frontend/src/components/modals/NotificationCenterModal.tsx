import { useEffect } from 'react';
import Modal from './Modal';
import styles from './NotificationCenterModal.module.css';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import {
  acknowledgeAllNotifications,
  acknowledgeNotificationById,
  deleteNotificationById,
  fetchNotifications
} from '@store/thunks/notifications';

interface NotificationCenterModalProps {
  open: boolean;
  onClose: () => void;
}

const formatTime = (timestamp: string | null | undefined): string => {
  if (!timestamp) {
    return '—';
  }
  const parsed = new Date(timestamp);
  if (Number.isNaN(parsed.getTime())) {
    return timestamp;
  }
  return `${parsed.toLocaleDateString()} ${parsed.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })}`;
};

function NotificationCenterModal({ open, onClose }: NotificationCenterModalProps) {
  const dispatch = useAppDispatch();
  const notificationsState = useAppSelector((state) => state.notifications);
  const {
    items,
    unreadCount,
    status,
    total,
    acknowledgingIds,
    deletingIds,
    lastFetchedAt
  } = notificationsState;

  useEffect(() => {
    if (!open) {
      return;
    }
    if (status === 'idle') {
      void dispatch(fetchNotifications({ limit: 30 }));
      return;
    }
    const timer = window.setInterval(() => {
      void dispatch(fetchNotifications({ limit: 30 }));
    }, 20_000);
    return () => {
      window.clearInterval(timer);
    };
  }, [dispatch, open, status]);

  const handleRefresh = () => {
    void dispatch(fetchNotifications({ limit: 30 }));
  };

  const handleMarkAllRead = () => {
    void dispatch(acknowledgeAllNotifications());
  };

  const handleMarkRead = (id: string) => {
    void dispatch(acknowledgeNotificationById(id));
  };

  const handleDelete = (id: string) => {
    void dispatch(deleteNotificationById(id));
  };

  const loading = status === 'loading';

  return (
    <Modal
      open={open}
      onClose={onClose}
      title="通知中心"
      subtitle="查看系统推送的实时告警、执行结果与消息提醒"
      size="md"
    >
      <div className={styles.container}>
        <div className={styles.summary}>
          <div className={styles.badges}>
            <span className={styles.badge}>共 {total}</span>
            <span className={styles.badge}>未读 {unreadCount}</span>
            <span className={styles.badge}>最近刷新：{lastFetchedAt ? formatTime(lastFetchedAt) : '—'}</span>
          </div>
          <div className={styles.actions}>
            <button type="button" className={styles.actionButton} onClick={handleRefresh} disabled={loading}>
              {loading ? '刷新中…' : '手动刷新'}
            </button>
            <button type="button" className={styles.actionButton} onClick={handleMarkAllRead} disabled={!unreadCount}>
              全部标记已读
            </button>
          </div>
        </div>
        <div className={styles.list}>
          {items.map((item) => {
            const acknowledging = acknowledgingIds.includes(item.id);
            const deleting = deletingIds.includes(item.id);
            return (
              <div
                key={item.id}
                className={`${styles.item} ${item.read ? '' : styles.itemUnread}`.trim()}
              >
                <div className={styles.messageGroup}>
                  <div className={styles.messageTitle}>{item.title || '系统通知'}</div>
                  <div>{item.message || '—'}</div>
                  <div className={styles.messageMeta}>
                    <span>级别：{item.severity}</span>
                    <span>时间：{formatTime(item.timestamp)}</span>
                    {item.acknowledgedAt ? (
                      <span>已确认：{formatTime(item.acknowledgedAt)}</span>
                    ) : null}
                  </div>
                </div>
                <div className={styles.itemActions}>
                  <button
                    type="button"
                    className={`${styles.itemButton} ${styles.itemButtonSecondary}`.trim()}
                    onClick={() => handleDelete(item.id)}
                    disabled={deleting}
                  >
                    {deleting ? '删除中…' : '删除'}
                  </button>
                  <button
                    type="button"
                    className={styles.itemButton}
                    onClick={() => handleMarkRead(item.id)}
                    disabled={item.read || acknowledging}
                  >
                    {acknowledging ? '操作中…' : item.read ? '已读' : '标记已读'}
                  </button>
                </div>
              </div>
            );
          })}
          {!items.length && !loading ? (
            <div className={styles.emptyState}>暂无通知，系统运行正常。</div>
          ) : null}
          {loading ? <div className={styles.loadingText}>正在同步最新通知数据...</div> : null}
        </div>
      </div>
    </Modal>
  );
}

export default NotificationCenterModal;
