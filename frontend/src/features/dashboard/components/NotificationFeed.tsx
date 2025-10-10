import PanelCard from './PanelCard';
import styles from './NotificationFeed.module.css';
import { NotificationItem } from '../types';

interface NotificationFeedProps {
  notifications: NotificationItem[];
  onMarkAllRead?: () => void;
}

function NotificationFeed({ notifications, onMarkAllRead }: NotificationFeedProps) {
  return (
    <PanelCard
      title="通知中心"
      subtitle="风险告警与系统通知"
      actions={onMarkAllRead ? [{ label: '全部标记已读', onClick: onMarkAllRead }] : undefined}
    >
      <div className={styles.list}>
        {notifications.map((notification) => (
          <article
            key={notification.id}
            className={`${styles.item} ${styles[notification.severity]}`}
          >
            <div className={styles.itemInfo}>
              <span className={styles.title}>{notification.title}</span>
              <span className={styles.timestamp}>
                {new Date(notification.timestamp).toLocaleTimeString()}
              </span>
            </div>
            <p className={styles.message}>{notification.message}</p>
          </article>
        ))}
      </div>
    </PanelCard>
  );
}

export default NotificationFeed;
