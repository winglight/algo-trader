import clsx from 'clsx';
import ServiceStatusPanel from '@features/dashboard/components/ServiceStatusPanel';
import { useAppSelector } from '@store/hooks';
import styles from './TopBar.module.css';

interface TopBarProps {
  onOpenData: () => void;
  onOpenNotifications: () => void;
  onOpenLogs: () => void;
  onOpenConfiguration: () => void;
}

function TopBar({ onOpenData, onOpenNotifications, onOpenLogs, onOpenConfiguration }: TopBarProps) {
  const { status, lastHeartbeat } = useAppSelector((state) => state.realtime);
  const unreadCount = useAppSelector((state) => state.notifications.unreadCount);
  const { user } = useAppSelector((state) => state.auth);

  const roleLabel = user?.roles?.length ? user.roles.join(', ') : '';
  const isConnected = status === 'connected';
  const statusText =
    status === 'connected'
      ? 'WebSocket 已连接'
      : status === 'connecting'
        ? '正在连接'
        : 'WebSocket 离线';
  const heartbeatLabel = lastHeartbeat
    ? new Date(lastHeartbeat).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })
    : status === 'connecting'
      ? '握手中'
      : '等待连接';

  return (
    <header className={styles.topBar}>
      <div className={styles.leftGroup}>
        <div className={styles.branding}>
          <div className={styles.logo}>AT</div>
          <div className={styles.brandText}>
            <div className={styles.title}>Algo Trader 控制台</div>
          </div>
        </div>
      </div>
      <div className={styles.centerGroup}>
        <div className={styles.statusPill}>
          <span className={clsx(styles.statusDot, { [styles.statusDotDanger]: !isConnected })} />
          {statusText}
        </div>
        <div className={styles.statusPill}>
          <span className={clsx(styles.statusDot, { [styles.statusDotDanger]: !isConnected })} />
          上次心跳：{heartbeatLabel}
        </div>
      </div>
      <div className={styles.rightGroup}>
        <ServiceStatusPanel />
        <button type="button" className={styles.iconButton} onClick={onOpenData}>
          数据
        </button>
        <button type="button" className={styles.iconButton} onClick={onOpenConfiguration}>
          配置
        </button>
        <button type="button" className={styles.iconButton} onClick={onOpenNotifications}>
          通知
          {unreadCount > 0 ? <span className={styles.badge}>{unreadCount}</span> : null}
        </button>
        <button type="button" className={styles.iconButton} onClick={onOpenLogs}>
          日志
        </button>
        <button
          type="button"
          className={clsx(styles.iconButton, styles.linkButton)}
          onClick={() => window.open('/optimizer/plans', '_blank', 'noopener,noreferrer')}
        >
          优化计划
        </button>
        <div className={styles.userBadge}>
          <div className={styles.userInfo}>
            <span className={styles.userName}>{user?.username ?? '访客用户'}</span>
            <span className={styles.userRole}>{roleLabel || '访客模式'}</span>
          </div>
        </div>
      </div>
    </header>
  );
}

export default TopBar;
