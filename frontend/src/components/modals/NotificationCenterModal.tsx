import { ChangeEvent, useCallback, useEffect, useMemo, useState } from 'react';
import Modal from './Modal';
import styles from './NotificationCenterModal.module.css';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import {
  acknowledgeAllNotifications,
  acknowledgeNotificationById,
  deleteNotificationById,
  fetchNotifications
} from '@store/thunks/notifications';
import {
  resetNotificationFilters,
  setNotificationChannel,
  setNotificationSearch,
  setNotificationSeverity,
  setNotificationSince,
  setNotificationStatus,
  setNotificationUnreadOnly
} from '@store/slices/notificationsSlice';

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

const toInputValue = (value: string | null | undefined): string => {
  if (!value) {
    return '';
  }
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) {
    return '';
  }
  const pad = (num: number) => String(num).padStart(2, '0');
  return `${parsed.getFullYear()}-${pad(parsed.getMonth() + 1)}-${pad(parsed.getDate())}T${pad(parsed.getHours())}:${pad(
    parsed.getMinutes()
  )}`;
};

const fromInputValue = (value: string): string | null => {
  if (!value) {
    return null;
  }
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) {
    return null;
  }
  return parsed.toISOString();
};

const severityLabels: Record<'all' | 'info' | 'warning' | 'error', string> = {
  all: '全部',
  info: '信息',
  warning: '警告',
  error: '错误'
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
    lastFetchedAt,
    filters
  } = notificationsState;

  const [statusFilter, setStatusFilter] = useState(filters.status);
  const [channelFilter, setChannelFilter] = useState(filters.channel);
  const [sinceInput, setSinceInput] = useState(toInputValue(filters.since));
  const [searchInput, setSearchInput] = useState(filters.search);
  const [unreadOnly, setUnreadOnly] = useState(filters.unreadOnly);

  useEffect(() => {
    if (!open) {
      return;
    }
    if (status === 'idle') {
      void dispatch(fetchNotifications({ limit: 50 }));
      return;
    }
    const timer = window.setInterval(() => {
      void dispatch(fetchNotifications({ limit: 50 }));
    }, 20_000);
    return () => {
      window.clearInterval(timer);
    };
  }, [dispatch, open, status]);

  useEffect(() => {
    if (!open) {
      return;
    }
    setStatusFilter(filters.status);
    setChannelFilter(filters.channel);
    setSinceInput(toInputValue(filters.since));
    setSearchInput(filters.search);
    setUnreadOnly(filters.unreadOnly);
  }, [filters.channel, filters.search, filters.since, filters.status, filters.unreadOnly, open]);

  const availableChannels = useMemo(() => {
    const unique = new Set<string>();
    items.forEach((item) => {
      if (item.channel) {
        unique.add(item.channel);
      }
    });
    return Array.from(unique.values()).sort((a, b) => a.localeCompare(b));
  }, [items]);

  const availableStatuses = useMemo(() => {
    const base = new Set(['', 'sent', 'pending', 'failed']);
    items.forEach((item) => {
      if (item.status) {
        base.add(item.status.toLowerCase());
      }
    });
    return Array.from(base.values()).sort((a, b) => a.localeCompare(b));
  }, [items]);

  const matchesFilters = useCallback(
    (skipSeverity = false) => (item: typeof items[number]) => {
      if (!skipSeverity && filters.severity !== 'all' && item.severity !== filters.severity) {
        return false;
      }
      if (filters.unreadOnly && item.read) {
        return false;
      }
      if (filters.status) {
        if (!item.status || item.status.toLowerCase() !== filters.status.toLowerCase()) {
          return false;
        }
      }
      if (filters.channel) {
        if (!item.channel || item.channel.toLowerCase() !== filters.channel.toLowerCase()) {
          return false;
        }
      }
      if (filters.since) {
        const sinceDate = new Date(filters.since);
        const itemDate = new Date(item.timestamp);
        if (Number.isFinite(sinceDate.getTime()) && Number.isFinite(itemDate.getTime())) {
          if (itemDate < sinceDate) {
            return false;
          }
        }
      }
      if (filters.search) {
        const keyword = filters.search.toLowerCase();
        const text = [
          item.title,
          item.message,
          item.channel ?? '',
          item.status ?? '',
          item.event ?? '',
          item.errorDetail ?? ''
        ]
          .join('\n')
          .toLowerCase();
        if (!text.includes(keyword)) {
          return false;
        }
      }
      return true;
    },
    [filters]
  );

  const filteredWithoutSeverity = useMemo(
    () => items.filter(matchesFilters(true)),
    [items, matchesFilters]
  );

  const severityBreakdown = useMemo(() => {
    return filteredWithoutSeverity.reduce(
      (acc, item) => {
        acc[item.severity] += 1;
        return acc;
      },
      { info: 0, warning: 0, error: 0 }
    );
  }, [filteredWithoutSeverity]);

  const filteredItems = useMemo(
    () => filteredWithoutSeverity.filter(matchesFilters(false)),
    [filteredWithoutSeverity, matchesFilters]
  );

  const filteredUnreadCount = useMemo(
    () => filteredItems.filter((item) => !item.read).length,
    [filteredItems]
  );

  const handleRefresh = () => {
    void dispatch(
      fetchNotifications({ limit: 50, unreadOnly: filters.unreadOnly ? true : undefined })
    );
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

  const applyFilters = () => {
    const sinceIso = fromInputValue(sinceInput);
    dispatch(setNotificationStatus(statusFilter));
    dispatch(setNotificationChannel(channelFilter));
    dispatch(setNotificationUnreadOnly(unreadOnly));
    dispatch(setNotificationSince(sinceIso));
    dispatch(setNotificationSearch(searchInput.trim()));
    void dispatch(
      fetchNotifications({ limit: 50, unreadOnly: unreadOnly ? true : undefined })
    );
  };

  const handleSinceChange = (event: ChangeEvent<HTMLInputElement>) => {
    setSinceInput(event.target.value);
  };

  const handleReset = () => {
    dispatch(resetNotificationFilters());
    setStatusFilter('');
    setChannelFilter('');
    setSinceInput('');
    setSearchInput('');
    setUnreadOnly(false);
    void dispatch(fetchNotifications({ limit: 50 }));
  };

  const handleSeveritySelect = (value: 'all' | 'info' | 'warning' | 'error') => {
    dispatch(setNotificationSeverity(value));
  };

  return (
    <Modal
      open={open}
      onClose={onClose}
      title="通知中心"
      subtitle="查看系统推送的实时告警、执行结果与消息提醒"
      size="md"
    >
      <div className={styles.container}>
        <div className={styles.statsRow}>
          <div className={styles.statCard}>
            <span className={styles.statLabel}>全部通知</span>
            <span className={styles.statValue}>{total}</span>
          </div>
          <div className={styles.statCard}>
            <span className={styles.statLabel}>未读</span>
            <span className={styles.statValue}>{unreadCount}</span>
          </div>
          <div className={styles.statCard}>
            <span className={styles.statLabel}>筛选结果</span>
            <span className={styles.statValue}>{filteredItems.length}</span>
          </div>
          <div className={styles.statCard}>
            <span className={styles.statLabel}>筛选未读</span>
            <span className={styles.statValue}>{filteredUnreadCount}</span>
          </div>
          <div className={styles.statCard}>
            <span className={styles.statLabel}>最近刷新</span>
            <span className={styles.statValue}>{lastFetchedAt ? formatTime(lastFetchedAt) : '—'}</span>
          </div>
        </div>
        <div className={styles.toolbar}>
          <div className={styles.severityChips}>
            {(Object.keys(severityLabels) as Array<'all' | 'info' | 'warning' | 'error'>).map((key) => {
              const count =
                key === 'all'
                  ? filteredWithoutSeverity.length
                  : severityBreakdown[key as 'info' | 'warning' | 'error'];
              const active = filters.severity === key;
              return (
                <button
                  type="button"
                  key={key}
                  className={`${styles.severityChip} ${active ? styles.severityChipActive : ''}`.trim()}
                  onClick={() => handleSeveritySelect(key)}
                >
                  <span>{severityLabels[key]}</span>
                  <span className={styles.severityCount}>{count}</span>
                </button>
              );
            })}
          </div>
          <div className={styles.actions}>
            <button type="button" className={styles.actionButton} onClick={handleRefresh} disabled={loading}>
              {loading ? '刷新中…' : '刷新'}
            </button>
            <button type="button" className={styles.actionButton} onClick={handleMarkAllRead} disabled={!unreadCount}>
              全部已读
            </button>
          </div>
        </div>
        <div className={styles.filters}>
          <div className={styles.filterField}>
            <label className={styles.filterLabel} htmlFor="notificationStatus">
              状态
            </label>
            <select
              id="notificationStatus"
              className={styles.select}
              value={statusFilter}
              onChange={(event) => setStatusFilter(event.target.value)}
            >
              {availableStatuses.map((value) => (
                <option key={value || 'all'} value={value}>
                  {value ? value.toUpperCase() : '全部'}
                </option>
              ))}
            </select>
          </div>
          <div className={styles.filterField}>
            <label className={styles.filterLabel} htmlFor="notificationChannel">
              渠道
            </label>
            <select
              id="notificationChannel"
              className={styles.select}
              value={channelFilter}
              onChange={(event) => setChannelFilter(event.target.value)}
            >
              <option value="">全部</option>
              {availableChannels.map((channel) => (
                <option key={channel} value={channel}>
                  {channel}
                </option>
              ))}
            </select>
          </div>
          <div className={styles.filterField}>
            <label className={styles.filterLabel} htmlFor="notificationSince">
              起始时间
            </label>
            <input
              id="notificationSince"
              className={styles.input}
              type="datetime-local"
              value={sinceInput}
              onChange={handleSinceChange}
            />
          </div>
          <div className={styles.filterField}>
            <label className={styles.filterLabel} htmlFor="notificationSearch">
              关键字
            </label>
            <input
              id="notificationSearch"
              className={styles.input}
              type="search"
              placeholder="标题 / 内容 / 渠道"
              value={searchInput}
              onChange={(event) => setSearchInput(event.target.value)}
            />
          </div>
          <div className={`${styles.filterField} ${styles.filterToggle}`}>
            <label className={styles.filterLabel} htmlFor="notificationUnreadOnly">
              仅显示未读
            </label>
            <label className={styles.switch}>
              <input
                id="notificationUnreadOnly"
                type="checkbox"
                checked={unreadOnly}
                onChange={(event) => setUnreadOnly(event.target.checked)}
              />
              <span className={styles.slider} />
            </label>
          </div>
          <div className={styles.filterActions}>
            <button type="button" className={styles.filterButtonPrimary} onClick={applyFilters}>
              应用筛选
            </button>
            <button type="button" className={styles.filterButtonSecondary} onClick={handleReset}>
              重置
            </button>
          </div>
        </div>
        <div className={styles.list}>
          {filteredItems.map((item) => {
            const acknowledging = acknowledgingIds.includes(item.id);
            const deleting = deletingIds.includes(item.id);
            return (
              <div
                key={item.id}
                className={`${styles.item} ${item.read ? '' : styles.itemUnread}`.trim()}
              >
                <div className={styles.messageGroup}>
                  <div className={styles.messageTitle}>{item.title || '系统通知'}</div>
                  <div className={styles.messageBody}>{item.message || '—'}</div>
                  <div className={styles.messageMeta}>
                    <span className={`${styles.severityBadge} ${styles[`severity-${item.severity}`]}`.trim()}>
                      {item.severity.toUpperCase()}
                    </span>
                    <span>时间：{formatTime(item.timestamp)}</span>
                    {item.channel ? <span>渠道：{item.channel}</span> : null}
                    {item.status ? <span>状态：{item.status.toUpperCase()}</span> : null}
                    {item.event ? <span>事件：{item.event}</span> : null}
                    {item.acknowledgedAt ? (
                      <span>已确认：{formatTime(item.acknowledgedAt)}</span>
                    ) : null}
                    {item.errorDetail ? <span className={styles.errorText}>错误：{item.errorDetail}</span> : null}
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
          {!filteredItems.length && items.length ? (
            <div className={styles.emptyState}>没有符合筛选条件的通知。</div>
          ) : null}
          {loading ? <div className={styles.loadingText}>正在同步最新通知数据...</div> : null}
        </div>
      </div>
    </Modal>
  );
}

export default NotificationCenterModal;
