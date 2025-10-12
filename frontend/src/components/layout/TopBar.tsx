import clsx from 'clsx';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import { logout, openLoginDialog } from '@store/slices/authSlice';
import styles from './TopBar.module.css';

function TopBar() {
  const dispatch = useAppDispatch();
  const { status, lastHeartbeat } = useAppSelector((state) => state.realtime);
  const unreadCount = useAppSelector((state) => state.notifications.unreadCount);
  const { user, token } = useAppSelector((state) => state.auth);
  const roleLabel = user?.roles?.length ? user.roles.join(', ') : '未分配角色';

  const handleAuthAction = () => {
    if (token) {
      dispatch(logout());
      return;
    }
    dispatch(openLoginDialog());
  };

  const isConnected = status === 'connected';
  const statusText =
    status === 'connected' ? 'WebSocket 在线' : status === 'connecting' ? 'WebSocket 连接中' : 'WebSocket 离线';
  const heartbeatLabel = lastHeartbeat
    ? new Date(lastHeartbeat).toLocaleTimeString()
    : status === 'connecting'
      ? '正在握手'
      : '等待连接';

  return (
    <header className={styles.topBar}>
      <div className={styles.branding}>
        <span className={styles.logo}>AT</span>
        <div>
          <div className={styles.title}>Algo Trader 控制台</div>
          <div className={styles.subtitle}>主程序前端框架</div>
        </div>
      </div>
      <div className={styles.rightSection}>
        <div className={styles.statusGroup}>
          <span className={styles.statusPill}>
            <span
              className={clsx(styles.statusDot, {
                [styles.statusDotDanger]: !isConnected
              })}
            />
            {statusText}
          </span>
          <span className={styles.statusPill}>
            <span
              className={clsx(styles.statusDot, {
                [styles.statusDotDanger]: !isConnected
              })}
            />
            上次心跳：{heartbeatLabel}
          </span>
        </div>
        <div className={styles.actions}>
          <button type="button" className={styles.actionButton}>
            通知
            {unreadCount > 0 ? <span className={styles.badge}>{unreadCount}</span> : null}
          </button>
          <button type="button" className={styles.actionButton}>
            日志
          </button>
          <button type="button" className={styles.actionButton}>
            快捷指令
          </button>
        </div>
        <div className={styles.userBadge}>
          <div className={styles.userInfo}>
            <span className={styles.userName}>{user?.username ?? '访客用户'}</span>
            <span className={styles.userRole}>{user ? roleLabel : '未登录'}</span>
          </div>
          <button type="button" className={styles.authButton} onClick={handleAuthAction}>
            {token ? '退出' : '登录'}
          </button>
        </div>
      </div>
    </header>
  );
}

export default TopBar;
