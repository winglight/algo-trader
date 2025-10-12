import { useEffect, useMemo, type ReactNode } from 'react';
import PageHeader from './components/PageHeader';
import LoadingIndicator from '@components/layout/LoadingIndicator';
import RouteError from '@components/layout/RouteError';
import layoutStyles from './PageLayout.module.css';
import styles from './SettingsPage.module.css';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import { loadServiceStatuses, loadSystemInfo } from '@store/thunks/system';

const formatTimestamp = (value: string | null | undefined): string => {
  if (!value) {
    return '—';
  }
  try {
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) {
      return value;
    }
    return new Intl.DateTimeFormat('zh-CN', {
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit'
    }).format(date);
  } catch (error) {
    console.warn('格式化时间失败', error);
    return value;
  }
};

const formatBoolean = (value: boolean | undefined): string => (value ? '开启' : '关闭');

const statusLabel = (status: 'online' | 'error' | 'unknown'): string => {
  if (status === 'online') {
    return '在线';
  }
  if (status === 'error') {
    return '异常';
  }
  return '未知';
};

const statusClassName = (status: 'online' | 'error' | 'unknown'): string => {
  if (status === 'online') {
    return styles.statusOnline;
  }
  if (status === 'error') {
    return styles.statusError;
  }
  return styles.statusUnknown;
};

const kindLabel = (kind: 'application' | 'gateway' | 'service'): string => {
  if (kind === 'application') {
    return '核心应用';
  }
  if (kind === 'gateway') {
    return '网关服务';
  }
  return '下游服务';
};

interface InfoItem {
  label: string;
  value: ReactNode;
}

function SettingsPage() {
  const dispatch = useAppDispatch();
  const { info, services, infoStatus, servicesStatus, infoError, servicesError, infoUpdatedAt, servicesUpdatedAt } =
    useAppSelector((state) => state.system);

  useEffect(() => {
    if (infoStatus === 'idle') {
      void dispatch(loadSystemInfo());
    }
  }, [dispatch, infoStatus]);

  useEffect(() => {
    if (servicesStatus === 'idle') {
      void dispatch(loadServiceStatuses());
    }
  }, [dispatch, servicesStatus]);

  const refreshing = infoStatus === 'loading' || servicesStatus === 'loading';

  const headerActions = useMemo(() => {
    return [
      {
        label: '刷新',
        variant: 'outline' as const,
        onClick: () => {
          void dispatch(loadSystemInfo());
          void dispatch(loadServiceStatuses());
        },
        disabled: refreshing
      }
    ];
  }, [dispatch, refreshing]);

  const initialLoading = !info && !services.length && (infoStatus === 'loading' || servicesStatus === 'loading');
  if (initialLoading) {
    return <LoadingIndicator message="正在加载系统配置..." />;
  }

  if (!info && infoStatus === 'failed') {
    return <RouteError status={503} message={infoError ?? '无法加载系统信息'} />;
  }

  const infoItems: InfoItem[] = [
    { label: '系统名称', value: info?.name ?? '—' },
    { label: '版本号', value: info?.version ?? '—' },
    { label: '调试模式', value: info ? formatBoolean(info.debug) : '—' },
    {
      label: 'OpenAPI',
      value: info?.openapiUrl ? (
        <a href={info.openapiUrl} target="_blank" rel="noreferrer" className={styles.link}>
          {info.openapiUrl}
        </a>
      ) : (
        '—'
      )
    },
    {
      label: 'Swagger UI',
      value: info?.docsUrl ? (
        <a href={info.docsUrl} target="_blank" rel="noreferrer" className={styles.link}>
          {info.docsUrl}
        </a>
      ) : (
        '—'
      )
    },
    {
      label: 'ReDoc',
      value: info?.redocUrl ? (
        <a href={info.redocUrl} target="_blank" rel="noreferrer" className={styles.link}>
          {info.redocUrl}
        </a>
      ) : (
        '—'
      )
    },
    { label: '最近更新时间', value: formatTimestamp(infoUpdatedAt ?? info?.timestamp) }
  ];

  const servicesEmpty = services.length === 0;

  return (
    <div className={layoutStyles.page}>
      <PageHeader
        title="系统配置"
        description="查看主程序版本与下游服务状态，并执行必要的配置检查。"
        actions={headerActions}
      />
      <div className={styles.pageContent}>
        <section className={styles.systemSection}>
          {infoStatus === 'failed' && info ? <div className={styles.errorBanner}>{infoError}</div> : null}
          <div className={styles.infoGrid}>
            {infoItems.map((item) => (
              <div key={item.label} className={styles.infoCard}>
                <span className={styles.cardLabel}>{item.label}</span>
                <span className={styles.cardValue}>{item.value}</span>
              </div>
            ))}
          </div>
        </section>

        <section className={styles.servicesSection}>
          <div className={styles.servicesHeader}>
            <h2>下游服务状态</h2>
            <div className={styles.timestamp}>最近刷新：{formatTimestamp(servicesUpdatedAt ?? null)}</div>
          </div>
          {servicesStatus === 'failed' ? <div className={styles.errorBanner}>{servicesError}</div> : null}
          {servicesEmpty ? (
            <div className={styles.emptyState}>尚未配置任何下游服务。</div>
          ) : (
            <div className={styles.tableWrapper}>
              <table className={styles.servicesTable}>
                <thead>
                  <tr>
                    <th>服务名称</th>
                    <th>类型</th>
                    <th>状态</th>
                    <th>文档地址</th>
                    <th>最近获取</th>
                    <th>错误</th>
                  </tr>
                </thead>
                <tbody>
                  {services.map((service) => (
                    <tr key={`${service.name}-${service.kind}`}>
                      <td>{service.name}</td>
                      <td>{kindLabel(service.kind)}</td>
                      <td>
                        <span className={`${styles.statusBadge} ${statusClassName(service.status)}`}>
                          {statusLabel(service.status)}
                        </span>
                      </td>
                      <td>
                        {service.url ? (
                          <a href={service.url} target="_blank" rel="noreferrer" className={styles.link}>
                            {service.url}
                          </a>
                        ) : (
                          '—'
                        )}
                      </td>
                      <td>{formatTimestamp(service.fetchedAt)}</td>
                      <td>{service.error ?? '—'}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>
      </div>
    </div>
  );
}

export default SettingsPage;
