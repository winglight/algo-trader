import { useEffect, useMemo } from 'react';
import Modal from './Modal';
import styles from './ConfigurationModal.module.css';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import { loadServiceStatuses, loadSystemInfo } from '@store/thunks/system';
import { useTranslation } from '@i18n';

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

// 已移除服务状态面板，状态文案函数不再需要

function ConfigurationModal({ open, onClose }: ConfigurationModalProps) {
  const dispatch = useAppDispatch();
  const systemState = useAppSelector((state) => state.system);
  const { info, infoStatus, servicesStatus, infoUpdatedAt, servicesUpdatedAt } = systemState;
  const { t } = useTranslation();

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

  // 左侧操作与服务状态面板已移除，此处无需刷新按钮状态

  const infoItems = [
    { label: t('settings.info.name'), value: info?.name ?? '—' },
    { label: t('settings.info.version'), value: info?.version ?? '—' },
    { label: t('settings.info.debug'), value: info?.debug ? t('common.on') : t('common.off') },
    {
      label: t('settings.info.openapi'),
      value: info?.openapiUrl ? (
        <a className={styles.link} href={info.openapiUrl} target="_blank" rel="noreferrer">
          {info.openapiUrl}
        </a>
      ) : (
        '—'
      )
    },
    {
      label: t('settings.info.swagger'),
      value: info?.docsUrl ? (
        <a className={styles.link} href={info.docsUrl} target="_blank" rel="noreferrer">
          {info.docsUrl}
        </a>
      ) : (
        '—'
      )
    },
    {
      label: t('settings.info.redoc'),
      value: info?.redocUrl ? (
        <a className={styles.link} href={info.redocUrl} target="_blank" rel="noreferrer">
          {info.redocUrl}
        </a>
      ) : (
        '—'
      )
    },
    { label: t('settings.info.last_updated'), value: formatTimestamp(infoUpdatedAt ?? info?.timestamp ?? null) }
  ];

  const riskDefaults = info?.riskDefaults ?? null;

  const riskItems = useMemo(() => {
    if (!riskDefaults) {
      return [];
    }

    const percent = (value: number): string => `${(value * 100).toFixed(2)}%`;

    return [
      { label: t('settings.risk.stop_loss_ratio'), value: percent(riskDefaults.stopLossRatio) },
      { label: t('settings.risk.take_profit_ratio'), value: percent(riskDefaults.takeProfitRatio) },
      { label: t('settings.risk.price_threshold'), value: percent(riskDefaults.priceThreshold) },
      { label: t('settings.risk.trailing_sl_tp'), value: riskDefaults.enableTrailingSlTp ? t('common.boolean.yes') : t('common.boolean.no') },
      { label: t('settings.risk.leverage_index'), value: `${riskDefaults.leverageIndexDefault.toFixed(0)}x` },
      { label: t('settings.risk.leverage_index_micro'), value: `${riskDefaults.leverageIndexMicroDefault.toFixed(0)}x` },
      { label: t('settings.risk.leverage_es'), value: `${(riskDefaults.leverageOverrides.ES ?? riskDefaults.leverageIndexDefault).toFixed(0)}x` },
      { label: t('settings.risk.leverage_mes'), value: `${(riskDefaults.leverageOverrides.MES ?? riskDefaults.leverageIndexMicroDefault).toFixed(0)}x` },
      { label: t('settings.risk.leverage_nq'), value: `${(riskDefaults.leverageOverrides.NQ ?? riskDefaults.leverageIndexDefault).toFixed(0)}x` },
      { label: t('settings.risk.leverage_mnq'), value: `${(riskDefaults.leverageOverrides.MNQ ?? riskDefaults.leverageIndexMicroDefault).toFixed(0)}x` },
      { label: t('settings.risk.leverage_ym'), value: `${(riskDefaults.leverageOverrides.YM ?? riskDefaults.leverageIndexDefault).toFixed(0)}x` },
      { label: t('settings.risk.leverage_mym'), value: `${(riskDefaults.leverageOverrides.MYM ?? riskDefaults.leverageIndexMicroDefault).toFixed(0)}x` },
      { label: t('settings.risk.leverage_rty'), value: `${(riskDefaults.leverageOverrides.RTY ?? riskDefaults.leverageIndexDefault).toFixed(0)}x` },
      { label: t('settings.risk.leverage_m2k'), value: `${(riskDefaults.leverageOverrides.M2K ?? riskDefaults.leverageIndexMicroDefault).toFixed(0)}x` },
      { label: t('settings.risk.leverage_vx'), value: `${(riskDefaults.leverageOverrides.VX ?? 10).toFixed(0)}x` },
      { label: t('settings.risk.cb_daily_r'), value: riskDefaults.cbDailyR.toFixed(2) },
      { label: t('settings.risk.cb_streak'), value: `${riskDefaults.cbStreak}` },
      { label: t('settings.risk.risk_per_trade_r'), value: riskDefaults.riskPerTradeR.toFixed(3) },
      { label: t('settings.risk.rv_ref_value'), value: riskDefaults.rvRefValue.toFixed(2) },
      { label: t('settings.risk.rv_ref_method'), value: riskDefaults.rvRefMethod || 'static' },
      { label: t('settings.risk.vol_window'), value: `${riskDefaults.volWindow}` },
      { label: t('settings.risk.dd_step'), value: riskDefaults.ddStep.toFixed(2) },
      { label: t('settings.risk.dd_max_steps'), value: `${riskDefaults.ddMaxSteps}` },
      { label: t('settings.risk.dd_scale'), value: riskDefaults.ddScale.toFixed(2) },
      { label: t('settings.risk.contract_rounding'), value: riskDefaults.contractRounding }
    ];
  }, [riskDefaults]);

  return (
    <Modal
      open={open}
      onClose={onClose}
      title={t('modals.configuration.title')}
      subtitle={t('modals.configuration.subtitle')}
      size="lg"
    >
      <div className={styles.container}>
        <div className={styles.section}>
          <div className={styles.sectionTitle}>{t('modals.configuration.system.title')}</div>
          <div className={styles.sectionSubtitle}>
            {t('modals.configuration.system.last_refresh_prefix')}{formatTimestamp(infoUpdatedAt ?? null)} · {t('modals.configuration.system.services_refresh_prefix')}{formatTimestamp(servicesUpdatedAt ?? null)}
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
          <div className={styles.sectionTitle}>{t('modals.configuration.risk.title')}</div>
          <div className={styles.sectionSubtitle}>{t('modals.configuration.risk.subtitle')}</div>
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
            <div className={styles.empty}>{t('settings.risk.empty')}</div>
          )}
        </div>
      </div>
    </Modal>
  );
}

export default ConfigurationModal;
