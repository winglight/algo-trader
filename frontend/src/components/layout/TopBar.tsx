import clsx from 'clsx';
import ServiceStatusPanel from '@features/dashboard/components/ServiceStatusPanel';
import { useAppSelector } from '@store/hooks';
import { useEffect, useMemo, useState } from 'react';
import { listActiveSubscriptions, type ActiveSubscriptionSummaryPayload } from '@services/marketApi';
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
  const token = useAppSelector((state) => state.auth.token);

  const [subscriptions, setSubscriptions] = useState<ActiveSubscriptionSummaryPayload[]>([]);
  const [subsError, setSubsError] = useState<string | null>(null);

  useEffect(() => {
    let mounted = true;
    let timer: ReturnType<typeof setInterval> | null = null;

    const load = async () => {
      try {
        if (!token) {
          if (mounted) {
            setSubscriptions([]);
          }
          return;
        }
        const items = await listActiveSubscriptions(token);
        if (mounted) {
          setSubscriptions(items);
          setSubsError(null);
        }
      } catch (err) {
        if (mounted) {
          setSubsError('加载订阅统计失败');
          setSubscriptions([]);
        }
      }
    };

    void load();
    timer = setInterval(() => void load(), 15000);

    return () => {
      mounted = false;
      if (timer) {
        clearInterval(timer);
      }
    };
  }, [token]);

  const domCount = useMemo(() => subscriptions.filter((s) => s.enableDom).length, [subscriptions]);
  const klineCount = useMemo(() => subscriptions.filter((s) => s.enableBars).length, [subscriptions]);
  const tickCount = useMemo(() => subscriptions.filter((s) => s.enableTicker).length, [subscriptions]);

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
        <button type="button" className={styles.iconButton} onClick={onOpenData} title={subsError ?? undefined}>
          {`D: ${domCount} K: ${klineCount} T: ${tickCount}`}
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
