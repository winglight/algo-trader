import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import clsx from 'clsx';
import PanelCard from './PanelCard';
import styles from './ServiceStatusPanel.module.css';
import {
  SystemApiError,
  fetchManagedServiceStatuses,
  restartManagedService,
  type ManagedServiceRestartResult,
  type ManagedServiceStatusEntry
} from '@services/systemApi';
import { useAppDispatch } from '@store/hooks';
import { addToast } from '@store/slices/toastSlice';

const MIN_AUTO_REFRESH_SECONDS = 5;
const MANUAL_REFRESH_COOLDOWN_SECONDS = 5;

const cacheStatusLabelMap: Record<string, string> = {
  ready: '已缓存',
  refreshing: '刷新中',
  cold: '未初始化',
  error: '错误',
  disabled: '未启用',
  unknown: '未知'
};

const cacheStatusClassMap: Record<string, string> = {
  ready: styles.cacheReady,
  refreshing: styles.cacheRefreshing,
  cold: styles.cacheCold,
  error: styles.cacheError,
  disabled: styles.cacheDisabled
};

const serviceStatusLabelMap: Record<ManagedServiceStatusEntry['status'], string> = {
  online: '在线',
  degraded: '性能下降',
  offline: '离线',
  unknown: '未知'
};

const serviceStatusClassMap: Record<ManagedServiceStatusEntry['status'], string> = {
  online: styles.statusOnline,
  degraded: styles.statusDegraded,
  offline: styles.statusOffline,
  unknown: styles.statusUnknown
};

const formatTimestamp = (value: string | null): string => {
  if (!value) {
    return '尚未更新';
  }
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return value;
  }
  return new Intl.DateTimeFormat('zh-CN', {
    hour12: false,
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit'
  }).format(date);
};

const formatRelativeTime = (value: string | null): string => {
  if (!value) {
    return '未知';
  }
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return value;
  }
  const diffSeconds = Math.max(0, Math.round((Date.now() - date.getTime()) / 1000));
  if (diffSeconds < 60) {
    return `${diffSeconds}s 前`;
  }
  if (diffSeconds < 3600) {
    return `${Math.floor(diffSeconds / 60)}m 前`;
  }
  if (diffSeconds < 86400) {
    return `${Math.floor(diffSeconds / 3600)}h 前`;
  }
  return new Intl.DateTimeFormat('zh-CN', {
    hour12: false,
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit'
  }).format(date);
};

const formatLatency = (value: number | null): string => {
  if (value == null) {
    return '—';
  }
  if (value < 1000) {
    return `${Math.round(value)}ms`;
  }
  return `${(value / 1000).toFixed(2)}s`;
};

type RestartStateStatus = 'idle' | 'loading' | 'success' | 'error';

interface ServiceRestartState {
  status: RestartStateStatus;
  message: string | null;
  detail: string | null;
  finishedAt: number | null;
  result: ManagedServiceRestartResult | null;
}

const describeRestartResult = (result: ManagedServiceRestartResult | null): string | null => {
  if (!result) {
    return null;
  }
  if (result.detail) {
    return result.detail;
  }
  if (result.statusCode != null) {
    return `Docker API 状态 ${result.statusCode}`;
  }
  return `返回码 ${result.returnCode}`;
};

function ServiceStatusPanel() {
  const dispatch = useAppDispatch();
  const [services, setServices] = useState<ManagedServiceStatusEntry[]>([]);
  const [cacheStatus, setCacheStatus] = useState<string>('unknown');
  const [cacheError, setCacheError] = useState<string | null>(null);
  const [lastUpdated, setLastUpdated] = useState<string | null>(null);
  const [loading, setLoading] = useState<boolean>(false);
  const [fetchError, setFetchError] = useState<string | null>(null);
  const [manualCooldown, setManualCooldown] = useState<number>(0);
  const [nextRefreshTarget, setNextRefreshTarget] = useState<number | null>(null);
  const [countdown, setCountdown] = useState<number | null>(null);
  const [restartStates, setRestartStates] = useState<Record<string, ServiceRestartState>>({});
  const [expandedServices, setExpandedServices] = useState<Record<string, boolean>>({});

  const autoRefreshTimeoutRef = useRef<number | null>(null);

  const clearAutoRefresh = useCallback(() => {
    if (autoRefreshTimeoutRef.current != null) {
      window.clearTimeout(autoRefreshTimeoutRef.current);
      autoRefreshTimeoutRef.current = null;
    }
  }, []);

  const loadStatuses = useCallback(async () => {
    setLoading(true);
    try {
      const result = await fetchManagedServiceStatuses();
      setServices(result.services);
      setCacheStatus(result.cache.status);
      setCacheError(result.cache.error ?? null);
      setLastUpdated(result.cache.lastUpdated);
      setFetchError(null);

      const nextSeconds = (() => {
        if (typeof result.cache.nextRefreshIn === 'number' && Number.isFinite(result.cache.nextRefreshIn)) {
          if (result.cache.nextRefreshIn > 0) {
            return result.cache.nextRefreshIn;
          }
        }
        if (typeof result.cache.refreshInterval === 'number' && Number.isFinite(result.cache.refreshInterval)) {
          if (result.cache.refreshInterval > 0) {
            return result.cache.refreshInterval;
          }
        }
        return null;
      })();

      clearAutoRefresh();
      if (nextSeconds != null) {
        const intervalMs = Math.max(nextSeconds, MIN_AUTO_REFRESH_SECONDS) * 1000;
        autoRefreshTimeoutRef.current = window.setTimeout(() => {
          void loadStatuses();
        }, intervalMs);
        setNextRefreshTarget(Date.now() + intervalMs);
      } else {
        setNextRefreshTarget(null);
      }
    } catch (error) {
      const message = error instanceof SystemApiError ? error.message : '获取服务状态失败';
      setFetchError(message);
      setCacheStatus('error');
      setCacheError(message);
      setNextRefreshTarget(null);
      clearAutoRefresh();
    } finally {
      setLoading(false);
    }
  }, [clearAutoRefresh]);

  useEffect(() => {
    void loadStatuses();
    return () => {
      clearAutoRefresh();
    };
  }, [clearAutoRefresh, loadStatuses]);

  useEffect(() => {
    if (nextRefreshTarget == null) {
      setCountdown(null);
      return;
    }
    const updateCountdown = () => {
      const remaining = Math.max(0, Math.round((nextRefreshTarget - Date.now()) / 1000));
      setCountdown(remaining);
    };
    updateCountdown();
    const intervalId = window.setInterval(updateCountdown, 1000);
    return () => {
      window.clearInterval(intervalId);
    };
  }, [nextRefreshTarget]);

  useEffect(() => {
    if (manualCooldown <= 0) {
      return;
    }
    const intervalId = window.setInterval(() => {
      setManualCooldown((value) => {
        if (value <= 1) {
          window.clearInterval(intervalId);
          return 0;
        }
        return value - 1;
      });
    }, 1000);
    return () => {
      window.clearInterval(intervalId);
    };
  }, [manualCooldown]);

  useEffect(() => {
    setRestartStates((previous) => {
      const serviceNames = new Set(services.map((service) => service.name));
      const next: Record<string, ServiceRestartState> = {};
      let changed = false;
      for (const [name, state] of Object.entries(previous)) {
        if (serviceNames.has(name)) {
          next[name] = state;
        } else {
          changed = true;
        }
      }
      if (changed || Object.keys(next).length !== Object.keys(previous).length) {
        return next;
      }
      return previous;
    });
  }, [services]);

  const toggleServiceDetails = useCallback((serviceName: string) => {
    setExpandedServices((prev) => ({
      ...prev,
      [serviceName]: !prev[serviceName]
    }));
  }, []);

  const handleRestartService = useCallback(
    async (service: ManagedServiceStatusEntry) => {
      const serviceName = service.name;
      setRestartStates((prev) => ({
        ...prev,
        [serviceName]: {
          status: 'loading',
          message: '正在执行重启…',
          detail: null,
          finishedAt: null,
          result: null
        }
      }));
      try {
        const result = await restartManagedService(serviceName);
        const succeeded = result.succeeded;
        const message = succeeded ? '重启成功' : '重启失败';
        const detailMessage = describeRestartResult(result);
        setRestartStates((prev) => ({
          ...prev,
          [serviceName]: {
            status: succeeded ? 'success' : 'error',
            message,
            detail: detailMessage,
            finishedAt: Date.now(),
            result
          }
        }));
        if (succeeded) {
          void loadStatuses();
        }
      } catch (error) {
        const message = error instanceof SystemApiError ? error.message : '重启失败';
        setRestartStates((prev) => ({
          ...prev,
          [serviceName]: {
            status: 'error',
            message,
            detail: null,
            finishedAt: Date.now(),
            result: null
          }
        }));
      }
    },
    [loadStatuses]
  );

  const handleManualRefresh = useCallback(() => {
    if (loading || manualCooldown > 0) {
      return;
    }
    setManualCooldown(MANUAL_REFRESH_COOLDOWN_SECONDS);
    void loadStatuses();
  }, [loadStatuses, loading, manualCooldown]);

  const summary = useMemo(() => {
    const total = services.length;
    const healthy = services.filter((service) => service.healthy).length;
    const offline = services.filter((service) => service.status === 'offline').length;
    const degraded = services.filter((service) => service.status === 'degraded').length;
    return { total, healthy, offline, degraded };
  }, [services]);

  const displayCacheStatus = loading ? 'refreshing' : cacheStatus;
  const cacheStatusLabel = cacheStatusLabelMap[displayCacheStatus] ?? cacheStatusLabelMap.unknown;
  const cacheBadgeClass = cacheStatusClassMap[displayCacheStatus] ?? styles.cacheCold;

  return (
    <PanelCard
      title="服务状态"
      actions={[
        {
          label: '刷新',
          onClick: handleManualRefresh,
          disabled: loading || manualCooldown > 0
        }
      ]}
    >
      <div className={styles.panel}>
        <div className={styles.summary}>
          <div className={styles.summaryHeader}>
            <div className={styles.summaryTitle}>缓存状态</div>
            <span className={clsx(styles.cacheBadge, cacheBadgeClass)}>{cacheStatusLabel}</span>
          </div>
          <div className={styles.summaryStats}>
            <span>
              <strong>{summary.healthy}</strong> / {summary.total} 正常
            </span>
            {summary.degraded > 0 ? <span>降级 {summary.degraded}</span> : null}
            {summary.offline > 0 ? <span className={styles.summaryAlert}>离线 {summary.offline}</span> : null}
          </div>
          <div className={styles.summaryMeta}>
            <span>
              <strong>上次更新时间:</strong> {formatTimestamp(lastUpdated)}
            </span>
            <span>
              <strong>下次刷新:</strong> {countdown != null ? `${countdown}s` : '未知'}
            </span>
          </div>
          {cacheError && !loading ? <div className={styles.fetchError}>{cacheError}</div> : null}
          {fetchError && !loading && fetchError !== cacheError ? (
            <div className={styles.fetchError}>{fetchError}</div>
          ) : null}
          {manualCooldown > 0 ? (
            <div className={styles.cooldownNotice}>手动刷新冷却中（{manualCooldown}s）</div>
          ) : null}
        </div>
        <div className={styles.list}>
          {services.length === 0 && !loading && !fetchError ? (
            <div className={styles.empty}>暂无托管服务</div>
          ) : null}
          {services.map((service) => {
            const restartInfo = service.restart;
            const restartState = restartStates[service.name];
            const restartButtonLabel = restartState?.status === 'loading' ? '重启中…' : '重启服务';
            const restartButtonClass = clsx(
              styles.restartButton,
              restartState?.status === 'loading' && styles.restartButtonLoading
            );
            const restartDetail = restartState?.detail ?? describeRestartResult(restartState?.result ?? null);
            const restartTitle = !restartInfo?.available && restartInfo?.reason ? restartInfo.reason : undefined;
            const onRestartClick = () => {
              if (restartState?.status === 'loading') {
                return;
              }
              if (!restartInfo?.available) {
                dispatch(
                  addToast({
                    message: restartInfo?.reason ?? '未配置重启方式',
                    variant: 'info',
                    duration: 5000,
                    preventDuplicates: true
                  })
                );
                return;
              }
              void handleRestartService(service);
            };
            const metadataEntries = Object.entries(service.metadata ?? {});
            const isExpanded = expandedServices[service.name] ?? false;
            const visibleMetadataEntries = isExpanded ? metadataEntries : metadataEntries.slice(0, 2);
            const hasHiddenMetadata = metadataEntries.length > visibleMetadataEntries.length;
            return (
              <div key={service.name} className={styles.serviceItem}>
                <div className={styles.serviceHeader}>
                  <div className={styles.serviceName}>{service.name}</div>
                  <div className={styles.serviceHeaderActions}>
                    <button
                      type="button"
                      className={restartButtonClass}
                      onClick={onRestartClick}
                      disabled={restartState?.status === 'loading'}
                      title={restartTitle ?? undefined}
                    >
                      {restartButtonLabel}
                    </button>
                    <span className={clsx(styles.statusBadge, serviceStatusClassMap[service.status])}>
                      {serviceStatusLabelMap[service.status]}
                    </span>
                  </div>
                </div>
                <div className={styles.serviceMeta}>
                  <span>
                    <strong>响应</strong>
                    {formatLatency(service.latencyMs)}
                  </span>
                  <span>
                    <strong>HTTP</strong>
                    {service.statusCode ?? '—'}
                  </span>
                  <span>
                    <strong>检测</strong>
                    {formatRelativeTime(service.lastChecked)}
                  </span>
                  {service.healthUrl ? (
                    <span>
                      <strong>接口</strong>
                      <a href={service.healthUrl} target="_blank" rel="noreferrer">
                        打开
                      </a>
                    </span>
                  ) : null}
                  {service.logPath ? (
                    <span>
                      <strong>日志</strong>
                      {service.logPath}
                    </span>
                  ) : null}
                </div>
                {service.error ? <div className={styles.serviceError}>{service.error}</div> : null}
                {visibleMetadataEntries.length > 0 ? (
                  <div
                    className={clsx(
                      styles.metadataList,
                      !isExpanded && hasHiddenMetadata && styles.metadataListCollapsed
                    )}
                  >
                    {visibleMetadataEntries.map(([key, value]) => (
                      <span key={key} className={styles.metadataItem}>
                        <strong>{key}</strong>
                        {String(value)}
                      </span>
                    ))}
                    {!isExpanded && hasHiddenMetadata ? (
                      <span className={styles.metadataEllipsis}>…</span>
                    ) : null}
                  </div>
                ) : null}
                {hasHiddenMetadata ? (
                  <button
                    type="button"
                    className={styles.toggleDetailsButton}
                    onClick={() => toggleServiceDetails(service.name)}
                  >
                    {isExpanded ? '收起详情' : '查看详情'}
                  </button>
                ) : null}
                {restartState && restartState.status !== 'loading' ? (
                  <div className={styles.restartMessageContainer}>
                    <span
                      className={clsx(
                        styles.restartMessage,
                        restartState.status === 'success' ? styles.restartSuccess : styles.restartError
                      )}
                    >
                      {restartState.message}
                      {restartDetail ? ` · ${restartDetail}` : null}
                    </span>
                  </div>
                ) : null}
              </div>
            );
          })}
        </div>
      </div>
    </PanelCard>
  );
}

export default ServiceStatusPanel;
