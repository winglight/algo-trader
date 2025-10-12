import { useEffect, useMemo } from 'react';
import Modal from './Modal';
import styles from './ConfigurationModal.module.css';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import { loadServiceStatuses, loadSystemInfo } from '@store/thunks/system';

interface ConfigurationModalProps {
  open: boolean;
  onClose: () => void;
}

const formatTimestamp = (value: string | null | undefined): string => {
  if (!value) {
    return '—';
  }
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) {
    return value;
  }
  return `${parsed.toLocaleDateString()} ${parsed.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })}`;
};

const statusLabel = (status: 'online' | 'error' | 'unknown'): string => {
  if (status === 'online') {
    return '在线';
  }
  if (status === 'error') {
    return '异常';
  }
  return '未知';
};

function ConfigurationModal({ open, onClose }: ConfigurationModalProps) {
  const dispatch = useAppDispatch();
  const systemState = useAppSelector((state) => state.system);
  const { info, services, infoStatus, servicesStatus, infoUpdatedAt, servicesUpdatedAt } = systemState;

  useEffect(() => {
    if (!open) {
      return;
    }
    if (infoStatus === 'idle') {
      void dispatch(loadSystemInfo());
    }
    if (servicesStatus === 'idle') {
      void dispatch(loadServiceStatuses());
    }
  }, [dispatch, infoStatus, servicesStatus, open]);

  const refreshing = infoStatus === 'loading' || servicesStatus === 'loading';

  const infoItems = [
    { label: '系统名称', value: info?.name ?? '—' },
    { label: '版本号', value: info?.version ?? '—' },
    { label: '调试模式', value: info?.debug ? '开启' : '关闭' },
    {
      label: 'OpenAPI',
      value: info?.openapiUrl ? (
        <a className={styles.link} href={info.openapiUrl} target="_blank" rel="noreferrer">
          {info.openapiUrl}
        </a>
      ) : (
        '—'
      )
    },
    {
      label: 'Swagger UI',
      value: info?.docsUrl ? (
        <a className={styles.link} href={info.docsUrl} target="_blank" rel="noreferrer">
          {info.docsUrl}
        </a>
      ) : (
        '—'
      )
    },
    {
      label: 'ReDoc',
      value: info?.redocUrl ? (
        <a className={styles.link} href={info.redocUrl} target="_blank" rel="noreferrer">
          {info.redocUrl}
        </a>
      ) : (
        '—'
      )
    },
    { label: '最近更新时间', value: formatTimestamp(infoUpdatedAt ?? info?.timestamp ?? null) }
  ];

  const riskDefaults = info?.riskDefaults ?? null;

  const riskItems = useMemo(() => {
    if (!riskDefaults) {
      return [];
    }

    const percent = (value: number): string => `${(value * 100).toFixed(2)}%`;

    return [
      { label: '止损比例', value: percent(riskDefaults.stopLossRatio) },
      { label: '止盈比例', value: percent(riskDefaults.takeProfitRatio) },
      { label: '触发阈值', value: percent(riskDefaults.priceThreshold) },
      { label: '启用跟踪SL/TP', value: riskDefaults.enableTrailingSlTp ? '是' : '否' },
      { label: '指数合约杠杆', value: `${riskDefaults.leverageIndexDefault.toFixed(0)}x` },
      { label: '微型指数杠杆', value: `${riskDefaults.leverageIndexMicroDefault.toFixed(0)}x` },
      { label: 'ES 杠杆', value: `${(riskDefaults.leverageOverrides.ES ?? riskDefaults.leverageIndexDefault).toFixed(0)}x` },
      { label: 'MES 杠杆', value: `${(riskDefaults.leverageOverrides.MES ?? riskDefaults.leverageIndexMicroDefault).toFixed(0)}x` },
      { label: 'NQ 杠杆', value: `${(riskDefaults.leverageOverrides.NQ ?? riskDefaults.leverageIndexDefault).toFixed(0)}x` },
      { label: 'MNQ 杠杆', value: `${(riskDefaults.leverageOverrides.MNQ ?? riskDefaults.leverageIndexMicroDefault).toFixed(0)}x` },
      { label: 'YM 杠杆', value: `${(riskDefaults.leverageOverrides.YM ?? riskDefaults.leverageIndexDefault).toFixed(0)}x` },
      { label: 'MYM 杠杆', value: `${(riskDefaults.leverageOverrides.MYM ?? riskDefaults.leverageIndexMicroDefault).toFixed(0)}x` },
      { label: 'RTY 杠杆', value: `${(riskDefaults.leverageOverrides.RTY ?? riskDefaults.leverageIndexDefault).toFixed(0)}x` },
      { label: 'M2K 杠杆', value: `${(riskDefaults.leverageOverrides.M2K ?? riskDefaults.leverageIndexMicroDefault).toFixed(0)}x` },
      { label: 'VX 杠杆', value: `${(riskDefaults.leverageOverrides.VX ?? 10).toFixed(0)}x` },
      { label: '日亏损上限 (R)', value: riskDefaults.cbDailyR.toFixed(2) },
      { label: '连亏触发', value: `${riskDefaults.cbStreak}` },
      { label: '单笔风险 (R)', value: riskDefaults.riskPerTradeR.toFixed(3) },
      { label: '参考波动值', value: riskDefaults.rvRefValue.toFixed(2) },
      { label: '波动计算方式', value: riskDefaults.rvRefMethod || 'static' },
      { label: '波动窗口', value: `${riskDefaults.volWindow}` },
      { label: '回撤步长', value: riskDefaults.ddStep.toFixed(2) },
      { label: '最大回撤步数', value: `${riskDefaults.ddMaxSteps}` },
      { label: '回撤缩放', value: riskDefaults.ddScale.toFixed(2) },
      { label: '合约取整方式', value: riskDefaults.contractRounding }
    ];
  }, [riskDefaults]);

  return (
    <Modal
      open={open}
      onClose={onClose}
      title="配置中心"
      subtitle="集中管理系统配置、下游服务与实时连接状态"
      size="lg"
    >
      <div className={styles.container}>
        <div className={styles.sidebar}>
          <div className={styles.section}>
            <div className={styles.sectionTitle}>操作</div>
            <div className={styles.sectionSubtitle}>刷新配置状态或同步最新参数</div>
            <div className={styles.actions}>
              <button
                type="button"
                className={styles.actionButton}
                onClick={() => {
                  void dispatch(loadSystemInfo());
                  void dispatch(loadServiceStatuses());
                }}
                disabled={refreshing}
              >
                {refreshing ? '刷新中…' : '刷新状态'}
              </button>
            </div>
          </div>
          <div className={styles.section}>
            <div className={styles.sectionTitle}>服务状态</div>
            <div className={styles.sectionSubtitle}>监控风控、交易、行情等服务连接情况</div>
            <div className={styles.serviceList}>
              {services.length === 0 ? (
                <div className={styles.empty}>尚未同步到服务状态，请先触发刷新。</div>
              ) : (
                services.map((service) => (
                  <div key={`${service.name}-${service.kind}`} className={styles.serviceItem}>
                    <div className={styles.serviceMeta}>
                      <span className={styles.serviceName}>{service.name}</span>
                      <span className={styles.serviceDescription}>
                        {service.url ?? (service.error ? `异常：${service.error}` : '—')}
                      </span>
                      <span className={styles.sectionSubtitle}>
                        类型：{service.kind === 'gateway' ? '网关' : service.kind === 'application' ? '应用' : '服务'} · 最近获取：
                        {formatTimestamp(service.fetchedAt)}
                      </span>
                    </div>
                    <span
                      className={`${styles.statusBadge} ${
                        service.status === 'online'
                          ? styles.statusOnline
                          : service.status === 'error'
                            ? styles.statusError
                            : styles.statusUnknown
                      }`.trim()}
                    >
                      {statusLabel(service.status)}
                    </span>
                  </div>
                ))
              )}
            </div>
          </div>
        </div>
        <div className={styles.section}>
          <div className={styles.sectionTitle}>系统信息</div>
          <div className={styles.sectionSubtitle}>
            最近刷新：{formatTimestamp(infoUpdatedAt ?? null)} · 服务刷新：{formatTimestamp(servicesUpdatedAt ?? null)}
          </div>
          <div className={styles.infoGrid}>
            {infoItems.map((item) => (
              <div key={item.label} className={styles.infoCard}>
                <span className={styles.infoLabel}>{item.label}</span>
                <span>{item.value}</span>
              </div>
            ))}
          </div>
        </div>
        <div className={styles.section}>
          <div className={styles.sectionTitle}>风险默认配置</div>
          <div className={styles.sectionSubtitle}>同步后端 .env 中的风控参数，供前端自动计算参考。</div>
          {riskItems.length ? (
            <div className={styles.infoGrid}>
              {riskItems.map((item) => (
                <div key={item.label} className={styles.infoCard}>
                  <span className={styles.infoLabel}>{item.label}</span>
                  <span>{item.value}</span>
                </div>
              ))}
            </div>
          ) : (
            <div className={styles.empty}>未能获取风控配置，请确认后端配置后重新刷新。</div>
          )}
        </div>
      </div>
    </Modal>
  );
}

export default ConfigurationModal;
