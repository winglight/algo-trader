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

  const riskDefaults = info?.riskDefaults ?? null;

  const pct = (value: number) => `${(value * 100).toFixed(2)}%`;
  const leverage = (value: number) => `${Number(value.toFixed(2))}x`;

  const riskItems: InfoItem[] = riskDefaults
    ? [
        { label: '止损比例', value: pct(riskDefaults.stopLossRatio) },
        { label: '止盈比例', value: pct(riskDefaults.takeProfitRatio) },
        { label: '触发阈值', value: pct(riskDefaults.priceThreshold) },
        { label: '跟踪止盈止损', value: riskDefaults.enableTrailingSlTp ? '开启' : '关闭' },
        { label: '指数杠杆', value: leverage(riskDefaults.leverageIndexDefault) },
        { label: '微型指数杠杆', value: leverage(riskDefaults.leverageIndexMicroDefault) },
        { label: 'ES 杠杆', value: leverage(riskDefaults.leverageOverrides.ES ?? riskDefaults.leverageIndexDefault) },
        { label: 'MES 杠杆', value: leverage(riskDefaults.leverageOverrides.MES ?? riskDefaults.leverageIndexMicroDefault) },
        { label: 'NQ 杠杆', value: leverage(riskDefaults.leverageOverrides.NQ ?? riskDefaults.leverageIndexDefault) },
        { label: 'MNQ 杠杆', value: leverage(riskDefaults.leverageOverrides.MNQ ?? riskDefaults.leverageIndexMicroDefault) },
        { label: 'YM 杠杆', value: leverage(riskDefaults.leverageOverrides.YM ?? riskDefaults.leverageIndexDefault) },
        { label: 'MYM 杠杆', value: leverage(riskDefaults.leverageOverrides.MYM ?? riskDefaults.leverageIndexMicroDefault) },
        { label: 'RTY 杠杆', value: leverage(riskDefaults.leverageOverrides.RTY ?? riskDefaults.leverageIndexDefault) },
        { label: 'M2K 杠杆', value: leverage(riskDefaults.leverageOverrides.M2K ?? riskDefaults.leverageIndexMicroDefault) },
        { label: 'VX 杠杆', value: leverage(riskDefaults.leverageOverrides.VX ?? 10) },
        { label: '日亏损上限 (R)', value: riskDefaults.cbDailyR.toFixed(2) },
        { label: '连续亏损次数', value: riskDefaults.cbStreak },
        { label: '单笔风险 (R)', value: riskDefaults.riskPerTradeR.toFixed(3) },
        { label: '波动参考值', value: riskDefaults.rvRefValue.toFixed(2) },
        { label: '波动计算方式', value: riskDefaults.rvRefMethod },
        { label: '波动窗口', value: riskDefaults.volWindow },
        { label: '回撤步长', value: riskDefaults.ddStep.toFixed(2) },
        { label: '最大回撤步数', value: riskDefaults.ddMaxSteps },
        { label: '回撤缩放', value: riskDefaults.ddScale.toFixed(2) },
        { label: '合约取整方式', value: riskDefaults.contractRounding }
      ]
    : [];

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
        <section className={styles.riskSection}>
          <h2>风控默认参数</h2>
          <p className={styles.riskSubtitle}>以下参数来源于后端 .env 配置，供前端止盈止损计算参考。</p>
          {riskItems.length ? (
            <div className={styles.infoGrid}>
              {riskItems.map((item) => (
                <div key={item.label} className={styles.infoCard}>
                  <span className={styles.cardLabel}>{item.label}</span>
                  <span className={styles.cardValue}>{item.value}</span>
                </div>
              ))}
            </div>
          ) : (
            <div className={styles.emptyState}>暂未加载到风控配置，请检查系统状态后刷新。</div>
          )}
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
