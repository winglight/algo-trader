import { FormEvent, useEffect, useMemo, useState } from 'react';
import clsx from 'clsx';
import Modal from './Modal';
import styles from './RiskRuleEditorModal.module.css';
import type { RiskRuleItem } from '@features/dashboard/types';
import type { UpsertRiskRuleInput } from '@services/riskApi';
import { formatPriceWithTick } from '@features/dashboard/utils/priceFormatting';
import { computeExpectedPnl } from '../../utils/riskDefaults';

export interface RiskRuleRecommendations {
  stopLossPrice?: number | null;
  takeProfitPrice?: number | null;
  stopLossOffset?: number | null;
  takeProfitOffset?: number | null;
  stopLossRatio?: number | null;
  takeProfitRatio?: number | null;
}

export interface RiskRuleEditorContext {
  symbol?: string | null;
  basePrice?: number | null;
  quantity?: number | null;
  direction?: 'long' | 'short' | null;
  leverage?: number | null;
  recommended?: RiskRuleRecommendations | null;
}

interface RiskRuleEditorModalProps {
  open: boolean;
  rule: RiskRuleItem | null;
  submitting: boolean;
  error?: string | null;
  defaults?: Partial<UpsertRiskRuleInput> | null;
  context?: RiskRuleEditorContext | null;
  onSubmit: (values: UpsertRiskRuleInput) => void;
  onClose: () => void;
}

type RiskRuleFormType = UpsertRiskRuleInput['type'];

interface NumericGroupState {
  maxNet: string;
  maxLong: string;
  maxShort: string;
}

interface LossLimitState {
  maxUnrealized: string;
  maxUnrealizedPct: string;
}

interface AtrConfigState {
  lookback: string;
  barMinutes: string;
  streamInterval: string;
  updateThrottle: string;
  multiplierSl: string;
  multiplierTp: string;
  deltaThreshold: string;
}

interface FormState {
  symbol: string;
  enabled: boolean;
  type: RiskRuleFormType;
  stopLossOffset: string;
  takeProfitOffset: string;
  trailingDistance: string;
  trailingPercent: string;
  maxTimeSpan: string;
  positionLimit: NumericGroupState;
  lossLimit: LossLimitState;
  atrConfig: AtrConfigState;
  notes: string;
}

const DEFAULT_ATR_CONFIG: AtrConfigState = {
  lookback: '14',
  barMinutes: '5',
  streamInterval: '5',
  updateThrottle: '30',
  multiplierSl: '1',
  multiplierTp: '2',
  deltaThreshold: '0.25'
};

const DEFAULT_FIXED_STOP_LOSS_OFFSET = -5;
const DEFAULT_FIXED_TAKE_PROFIT_OFFSET = 10;
const DEFAULT_TRAILING_DISTANCE = '5';
const DEFAULT_TRAILING_PERCENT = '0.02';
const DEFAULT_MAX_TIME_SPAN = '0';

const DEFAULT_POSITION_LIMIT: NumericGroupState = {
  maxNet: '0',
  maxLong: '0',
  maxShort: '0'
};

const DEFAULT_LOSS_LIMIT: LossLimitState = {
  maxUnrealized: '0',
  maxUnrealizedPct: '0.02'
};

const parseNullableNumber = (value: string): number | null => {
  const trimmed = value.trim();
  if (!trimmed) {
    return null;
  }
  const parsed = Number(trimmed);
  if (Number.isNaN(parsed)) {
    return null;
  }
  return parsed;
};

const formatCurrency = (value: number | null): string => {
  if (value == null || Number.isNaN(value)) {
    return '—';
  }
  const sign = value < 0 ? '-' : '';
  return `${sign}$${Math.abs(value).toFixed(2)}`;
};

const formatOffsetInputValue = (value: number | string | null | undefined): string => {
  if (value == null || value === '') {
    return '';
  }
  const numeric = typeof value === 'string' ? Number(value) : value;
  if (!Number.isFinite(numeric)) {
    return '';
  }
  return numeric.toFixed(2);
};

const formatPriceValue = (value: number | null, symbol: string | null | undefined): string => {
  if (value == null || Number.isNaN(value)) {
    return '—';
  }
  return formatPriceWithTick(value, symbol);
};

const formatSignedOffset = (value: number | null | undefined): string | null => {
  if (value == null || Number.isNaN(value)) {
    return null;
  }
  if (Math.abs(value) < 0.005) {
    return '0.00';
  }
  const formatted = Math.abs(value).toFixed(2);
  return value > 0 ? `+${formatted}` : `-${formatted}`;
};

const formatRatioPercent = (value: number | null | undefined): string | null => {
  if (value == null || Number.isNaN(value)) {
    return null;
  }
  return `${(value * 100).toFixed(2)}%`;
};

const formatLeverage = (value: number | null | undefined): string | null => {
  if (value == null || Number.isNaN(value)) {
    return null;
  }
  const digits = value >= 10 ? 0 : value >= 5 ? 1 : 2;
  const numeric = Number(value.toFixed(digits));
  return `${numeric}x`;
};

const createInitialState = (
  rule: RiskRuleItem | null,
  defaults?: Partial<UpsertRiskRuleInput> | null
): FormState => ({
  symbol: rule?.symbol ?? defaults?.symbol ?? '',
  enabled: rule?.enabled ?? defaults?.enabled ?? true,
  type: rule?.type ?? defaults?.type ?? 'fixed',
  stopLossOffset:
    rule?.stopLossOffset != null
      ? formatOffsetInputValue(rule.stopLossOffset)
      : defaults?.stopLossOffset != null
        ? formatOffsetInputValue(defaults.stopLossOffset)
        : formatOffsetInputValue(DEFAULT_FIXED_STOP_LOSS_OFFSET),
  takeProfitOffset:
    rule?.takeProfitOffset != null
      ? formatOffsetInputValue(rule.takeProfitOffset)
      : defaults?.takeProfitOffset != null
        ? formatOffsetInputValue(defaults.takeProfitOffset)
        : formatOffsetInputValue(DEFAULT_FIXED_TAKE_PROFIT_OFFSET),
  trailingDistance:
    rule?.trailingDistance != null
      ? String(rule.trailingDistance)
      : defaults?.trailingDistance != null
        ? String(defaults.trailingDistance)
        : DEFAULT_TRAILING_DISTANCE,
  trailingPercent:
    rule?.trailingPercent != null
      ? String(rule.trailingPercent)
      : defaults?.trailingPercent != null
        ? String(defaults.trailingPercent)
        : DEFAULT_TRAILING_PERCENT,
  maxTimeSpan: rule?.maxTimeSpan ?? defaults?.maxTimeSpan ?? DEFAULT_MAX_TIME_SPAN,
  positionLimit: {
    maxNet:
      rule?.positionLimit?.maxNet != null
        ? String(rule.positionLimit.maxNet)
        : defaults?.positionLimit?.maxNet != null
          ? String(defaults.positionLimit.maxNet)
          : DEFAULT_POSITION_LIMIT.maxNet,
    maxLong:
      rule?.positionLimit?.maxLong != null
        ? String(rule.positionLimit.maxLong)
        : defaults?.positionLimit?.maxLong != null
          ? String(defaults.positionLimit.maxLong)
          : DEFAULT_POSITION_LIMIT.maxLong,
    maxShort:
      rule?.positionLimit?.maxShort != null
        ? String(rule.positionLimit.maxShort)
        : defaults?.positionLimit?.maxShort != null
          ? String(defaults.positionLimit.maxShort)
          : DEFAULT_POSITION_LIMIT.maxShort
  },
  lossLimit: {
    maxUnrealized:
      rule?.lossLimit?.maxUnrealized != null
        ? String(rule.lossLimit.maxUnrealized)
        : defaults?.lossLimit?.maxUnrealized != null
          ? String(defaults.lossLimit.maxUnrealized)
          : DEFAULT_LOSS_LIMIT.maxUnrealized,
    maxUnrealizedPct:
      rule?.lossLimit?.maxUnrealizedPct != null
        ? String(rule.lossLimit.maxUnrealizedPct)
        : defaults?.lossLimit?.maxUnrealizedPct != null
          ? String(defaults.lossLimit.maxUnrealizedPct)
          : DEFAULT_LOSS_LIMIT.maxUnrealizedPct
  },
  atrConfig: {
    lookback:
      rule?.atrConfig?.lookback != null
        ? String(rule.atrConfig.lookback)
        : defaults?.atrConfig?.lookback != null
          ? String(defaults.atrConfig.lookback)
          : DEFAULT_ATR_CONFIG.lookback,
    barMinutes:
      rule?.atrConfig?.barMinutes != null
        ? String(rule.atrConfig.barMinutes)
        : defaults?.atrConfig?.barMinutes != null
          ? String(defaults.atrConfig.barMinutes)
          : DEFAULT_ATR_CONFIG.barMinutes,
    streamInterval:
      rule?.atrConfig?.streamInterval != null
        ? String(rule.atrConfig.streamInterval)
        : defaults?.atrConfig?.streamInterval != null
          ? String(defaults.atrConfig.streamInterval)
          : DEFAULT_ATR_CONFIG.streamInterval,
    updateThrottle:
      rule?.atrConfig?.updateThrottle != null
        ? String(rule.atrConfig.updateThrottle)
        : defaults?.atrConfig?.updateThrottle != null
          ? String(defaults.atrConfig.updateThrottle)
          : DEFAULT_ATR_CONFIG.updateThrottle,
    multiplierSl:
      rule?.atrConfig?.multiplierSl != null
        ? String(rule.atrConfig.multiplierSl)
        : rule?.atrMultiplier != null
          ? String(rule.atrMultiplier)
        : defaults?.atrConfig?.multiplierSl != null
          ? String(defaults.atrConfig.multiplierSl)
          : DEFAULT_ATR_CONFIG.multiplierSl,
    multiplierTp:
      rule?.atrConfig?.multiplierTp != null
        ? String(rule.atrConfig.multiplierTp)
        : defaults?.atrConfig?.multiplierTp != null
          ? String(defaults.atrConfig.multiplierTp)
          : DEFAULT_ATR_CONFIG.multiplierTp,
    deltaThreshold:
      rule?.atrConfig?.deltaThreshold != null
        ? String(rule.atrConfig.deltaThreshold)
        : defaults?.atrConfig?.deltaThreshold != null
          ? String(defaults.atrConfig.deltaThreshold)
          : DEFAULT_ATR_CONFIG.deltaThreshold
  },
  notes: rule?.notes ?? defaults?.notes ?? ''
});

function RiskRuleEditorModal({
  open,
  rule,
  submitting,
  error,
  defaults,
  context,
  onSubmit,
  onClose
}: RiskRuleEditorModalProps) {
  const [form, setForm] = useState<FormState>(() => createInitialState(rule, defaults));

  useEffect(() => {
    if (open) {
      setForm(createInitialState(rule, defaults));
    }
  }, [open, rule, defaults]);

  const basePrice = context?.basePrice ?? null;
  const quantity = context?.quantity ?? null;
  const direction = context?.direction ?? null;
  const leverageLabel = formatLeverage(context?.leverage);
  const recommended = context?.recommended ?? null;
  const effectiveSymbol =
    form.symbol.trim() || defaults?.symbol || rule?.symbol || context?.symbol || null;
  const recommendedStopLossPrice = recommended?.stopLossPrice ?? null;
  const recommendedTakeProfitPrice = recommended?.takeProfitPrice ?? null;
  const recommendedStopLossOffset = recommended?.stopLossOffset ?? null;
  const recommendedTakeProfitOffset = recommended?.takeProfitOffset ?? null;
  const recommendedStopLossRatio = formatRatioPercent(recommended?.stopLossRatio);
  const recommendedTakeProfitRatio = formatRatioPercent(recommended?.takeProfitRatio);

  const referenceChips = useMemo(() => {
    const chips: string[] = [];
    if (basePrice != null && !Number.isNaN(basePrice)) {
      chips.push(`基准价 ${formatPriceValue(basePrice, effectiveSymbol)}`);
    }
    if (quantity != null && !Number.isNaN(quantity)) {
      const directionLabel =
        direction === 'short' ? '空头' : direction === 'long' ? '多头' : '持仓';
      const quantityLabel = Math.abs(quantity).toLocaleString('en-US');
      chips.push(`${directionLabel} ${quantityLabel}`);
    }
    if (leverageLabel) {
      chips.push(`杠杆 ${leverageLabel}`);
    }
    return chips;
  }, [basePrice, direction, effectiveSymbol, leverageLabel, quantity]);

  const stopLossOffsetValue = useMemo(() => {
    if (form.type !== 'fixed') {
      return null;
    }
    return parseNullableNumber(form.stopLossOffset);
  }, [form.stopLossOffset, form.type]);

  const takeProfitOffsetValue = useMemo(() => {
    if (form.type !== 'fixed') {
      return null;
    }
    return parseNullableNumber(form.takeProfitOffset);
  }, [form.takeProfitOffset, form.type]);

  const stopLossPriceValue = useMemo(() => {
    if (form.type !== 'fixed' || basePrice == null || stopLossOffsetValue == null) {
      return null;
    }
    return basePrice + stopLossOffsetValue;
  }, [basePrice, form.type, stopLossOffsetValue]);

  const takeProfitPriceValue = useMemo(() => {
    if (form.type !== 'fixed' || basePrice == null || takeProfitOffsetValue == null) {
      return null;
    }
    return basePrice + takeProfitOffsetValue;
  }, [basePrice, form.type, takeProfitOffsetValue]);

  const stopLossPricePreview = stopLossPriceValue ?? recommendedStopLossPrice ?? null;
  const takeProfitPricePreview = takeProfitPriceValue ?? recommendedTakeProfitPrice ?? null;

  const stopLossPreview = useMemo(() => {
    if (form.type !== 'fixed') {
      return null;
    }
    if (stopLossPriceValue != null) {
      const pnl = computeExpectedPnl(basePrice, stopLossPriceValue, quantity, direction);
      if (pnl != null) {
        return pnl;
      }
    }
    return stopLossOffsetValue;
  }, [basePrice, direction, form.type, quantity, stopLossOffsetValue, stopLossPriceValue]);

  const takeProfitPreview = useMemo(() => {
    if (form.type !== 'fixed') {
      return null;
    }
    if (takeProfitPriceValue != null) {
      const pnl = computeExpectedPnl(basePrice, takeProfitPriceValue, quantity, direction);
      if (pnl != null) {
        return pnl;
      }
    }
    return takeProfitOffsetValue;
  }, [basePrice, direction, form.type, quantity, takeProfitOffsetValue, takeProfitPriceValue]);

  const stopLossValueClass = clsx(
    styles.previewValue,
    stopLossPreview == null
      ? styles.previewValueNeutral
      : stopLossPreview >= 0
        ? styles.previewValuePositive
        : styles.previewValueNegative
  );

  const takeProfitValueClass = clsx(
    styles.previewValue,
    takeProfitPreview == null
      ? styles.previewValueNeutral
      : takeProfitPreview >= 0
        ? styles.previewValuePositive
        : styles.previewValueNegative
  );

  const handleSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();

    const payload: UpsertRiskRuleInput = {
      ruleId: rule?.id,
      symbol: form.symbol.trim() || null,
      enabled: form.enabled,
      type: form.type,
      stopLossOffset: parseNullableNumber(form.stopLossOffset),
      takeProfitOffset: parseNullableNumber(form.takeProfitOffset),
      trailingDistance: parseNullableNumber(form.trailingDistance),
      trailingPercent: parseNullableNumber(form.trailingPercent),
      maxTimeSpan:
        typeof form.maxTimeSpan === 'string' ? form.maxTimeSpan.trim() || null : null,
      positionLimit: {
        maxNet: parseNullableNumber(form.positionLimit.maxNet),
        maxLong: parseNullableNumber(form.positionLimit.maxLong),
        maxShort: parseNullableNumber(form.positionLimit.maxShort)
      },
      lossLimit: {
        maxUnrealized: parseNullableNumber(form.lossLimit.maxUnrealized),
        maxUnrealizedPct: parseNullableNumber(form.lossLimit.maxUnrealizedPct)
      },
      notes: form.notes.trim() || null,
      atrConfig:
        form.type === 'trailing' || form.type === 'atr_trailing'
          ? {
              lookback: parseNullableNumber(form.atrConfig.lookback),
              barMinutes: parseNullableNumber(form.atrConfig.barMinutes),
              streamInterval: parseNullableNumber(form.atrConfig.streamInterval),
              updateThrottle: parseNullableNumber(form.atrConfig.updateThrottle),
              multiplierSl: parseNullableNumber(form.atrConfig.multiplierSl),
              multiplierTp: parseNullableNumber(form.atrConfig.multiplierTp),
              deltaThreshold: parseNullableNumber(form.atrConfig.deltaThreshold)
            }
          : null
    };

    onSubmit(payload);
  };

  const symbolLabel = rule?.symbol ?? defaults?.symbol ?? context?.symbol ?? null;
  const modalTitle = rule
    ? `编辑风险规则 · ${symbolLabel ?? '全局'}`
    : `新增风险规则${symbolLabel ? ` · ${symbolLabel}` : ''}`;

  return (
    <Modal
      open={open}
      onClose={onClose}
      title={modalTitle}
      subtitle="配置风控止损、止盈、仓位及 ATR 规则。"
      size="lg"
    >
      <form className={styles.form} onSubmit={handleSubmit}>
        <section className={styles.section}>
          <div className={styles.sectionHeader}>
            <h3 className={styles.sectionTitle}>基础信息</h3>
            <div className={styles.switchGroup}>
              <label className={styles.switchLabel} htmlFor="risk-rule-enabled">
                启用
              </label>
              <input
                id="risk-rule-enabled"
                type="checkbox"
                checked={form.enabled}
                onChange={(event) =>
                  setForm((previous) => ({ ...previous, enabled: event.target.checked }))
                }
              />
            </div>
          </div>
          <div className={styles.gridTwoCols}>
            <label className={styles.field}>
              <span className={styles.label}>合约代码</span>
              <input
                className={styles.input}
                type="text"
                value={form.symbol}
                placeholder="例如 MNQ"
                onChange={(event) =>
                  setForm((previous) => ({ ...previous, symbol: event.target.value }))
                }
              />
            </label>
            <label className={styles.field}>
              <span className={styles.label}>规则类型</span>
              <select
                className={styles.select}
                value={form.type}
                onChange={(event) =>
                  setForm((previous) => ({
                    ...previous,
                    type: event.target.value as RiskRuleFormType
                  }))
                }
              >
                <option value="fixed">固定</option>
                <option value="trailing">价格跟踪</option>
                <option value="atr_trailing">ATR 跟踪</option>
              </select>
            </label>
          </div>
          {referenceChips.length > 0 ? (
            <div className={styles.referenceRow}>
              {referenceChips.map((chip) => (
                <span key={chip} className={styles.referenceChip}>
                  {chip}
                </span>
              ))}
            </div>
          ) : null}
        </section>

        <section className={styles.section}>
          <div className={styles.sectionHeader}>
            <h3 className={styles.sectionTitle}>
              {form.type === 'fixed'
                ? '固定止损 / 止盈'
                : form.type === 'atr_trailing'
                  ? 'ATR 跟踪参数'
                  : '跟踪参数'}
            </h3>
          </div>

          {form.type === 'fixed' ? (
            <>
              <div className={styles.gridThreeCols}>
                <label className={styles.field}>
                  <span className={styles.label}>止损偏移</span>
                  <input
                    className={styles.input}
                    type="number"
                    step="0.01"
                    value={form.stopLossOffset}
                    onChange={(event) =>
                      setForm((previous) => ({
                        ...previous,
                        stopLossOffset: event.target.value
                      }))
                    }
                  />
                  <span className={styles.hint}>
                    负值表示亏损金额
                    {recommendedStopLossPrice != null ? (
                      <>
                        {' · '}建议：{formatPriceValue(recommendedStopLossPrice, effectiveSymbol)}
                        {recommendedStopLossOffset != null
                          ? ` (${formatSignedOffset(recommendedStopLossOffset)})`
                          : null}
                        {recommendedStopLossRatio
                          ? ` · 比例：${recommendedStopLossRatio}`
                          : null}
                      </>
                    ) : null}
                  </span>
                </label>
                <label className={styles.field}>
                  <span className={styles.label}>止盈偏移</span>
                  <input
                    className={styles.input}
                    type="number"
                    step="0.01"
                    value={form.takeProfitOffset}
                    onChange={(event) =>
                      setForm((previous) => ({
                        ...previous,
                        takeProfitOffset: event.target.value
                      }))
                    }
                  />
                  <span className={styles.hint}>
                    正值表示盈利目标
                    {recommendedTakeProfitPrice != null ? (
                      <>
                        {' · '}建议：{formatPriceValue(recommendedTakeProfitPrice, effectiveSymbol)}
                        {recommendedTakeProfitOffset != null
                          ? ` (${formatSignedOffset(recommendedTakeProfitOffset)})`
                          : null}
                        {recommendedTakeProfitRatio
                          ? ` · 比例：${recommendedTakeProfitRatio}`
                          : null}
                      </>
                    ) : null}
                  </span>
                </label>
                <label className={styles.field}>
                  <span className={styles.label}>最长持仓时长</span>
                  <input
                    className={styles.input}
                    type="text"
                    placeholder="例如 1d、2h、30m"
                    value={form.maxTimeSpan}
                    onChange={(event) =>
                      setForm((previous) => ({
                        ...previous,
                        maxTimeSpan: event.target.value
                      }))
                    }
                  />
                </label>
              </div>

              <div className={styles.previewRow}>
                <div className={clsx(styles.previewCard, styles.previewLoss)}>
                  <span className={styles.previewLabel}>预期止损 PnL</span>
                  <span className={stopLossValueClass}>{formatCurrency(stopLossPreview)}</span>
                </div>
                <div className={clsx(styles.previewCard, styles.previewProfit)}>
                  <span className={styles.previewLabel}>预期止盈 PnL</span>
                  <span className={takeProfitValueClass}>{formatCurrency(takeProfitPreview)}</span>
                </div>
              </div>

              <div className={styles.pricePreviewRow}>
                <div className={styles.pricePreviewCard}>
                  <span className={styles.previewLabel}>预期止损价</span>
                  <span className={styles.previewValue}>
                    {formatPriceValue(stopLossPricePreview, effectiveSymbol)}
                  </span>
                </div>
                <div className={styles.pricePreviewCard}>
                  <span className={styles.previewLabel}>预期止盈价</span>
                  <span className={styles.previewValue}>
                    {formatPriceValue(takeProfitPricePreview, effectiveSymbol)}
                  </span>
                </div>
              </div>
            </>
          ) : (
            <>
              <div className={styles.gridThreeCols}>
                <label className={styles.field}>
                  <span className={styles.label}>跟踪距离</span>
                  <input
                    className={styles.input}
                    type="number"
                    step="0.01"
                    value={form.trailingDistance}
                    onChange={(event) =>
                      setForm((previous) => ({
                        ...previous,
                        trailingDistance: event.target.value
                      }))
                    }
                  />
                </label>
                <label className={styles.field}>
                  <span className={styles.label}>ATR 百分比</span>
                  <input
                    className={styles.input}
                    type="number"
                    step="0.01"
                    value={form.trailingPercent}
                    onChange={(event) =>
                      setForm((previous) => ({
                        ...previous,
                        trailingPercent: event.target.value
                      }))
                    }
                  />
                </label>
              </div>

              <div className={styles.atrGrid}>
                <label className={styles.field}>
                  <span className={styles.label}>ATR 回溯</span>
                  <input
                    className={styles.input}
                    type="number"
                    min="1"
                    step="1"
                    value={form.atrConfig.lookback}
                    onChange={(event) =>
                      setForm((previous) => ({
                        ...previous,
                        atrConfig: { ...previous.atrConfig, lookback: event.target.value }
                      }))
                    }
                  />
                </label>
                <label className={styles.field}>
                  <span className={styles.label}>Bar 分钟数</span>
                  <input
                    className={styles.input}
                    type="number"
                    min="1"
                    step="1"
                    value={form.atrConfig.barMinutes}
                    onChange={(event) =>
                      setForm((previous) => ({
                        ...previous,
                        atrConfig: { ...previous.atrConfig, barMinutes: event.target.value }
                      }))
                    }
                  />
                </label>
                <label className={styles.field}>
                  <span className={styles.label}>流数据间隔 (s)</span>
                  <input
                    className={styles.input}
                    type="number"
                    min="1"
                    step="1"
                    value={form.atrConfig.streamInterval}
                    onChange={(event) =>
                      setForm((previous) => ({
                        ...previous,
                        atrConfig: { ...previous.atrConfig, streamInterval: event.target.value }
                      }))
                    }
                  />
                </label>
                <label className={styles.field}>
                  <span className={styles.label}>刷新节流 (s)</span>
                  <input
                    className={styles.input}
                    type="number"
                    min="1"
                    step="0.1"
                    value={form.atrConfig.updateThrottle}
                    onChange={(event) =>
                      setForm((previous) => ({
                        ...previous,
                        atrConfig: { ...previous.atrConfig, updateThrottle: event.target.value }
                      }))
                    }
                  />
                </label>
                <label className={styles.field}>
                  <span className={styles.label}>止损倍数</span>
                  <input
                    className={styles.input}
                    type="number"
                    step="0.1"
                    value={form.atrConfig.multiplierSl}
                    onChange={(event) =>
                      setForm((previous) => ({
                        ...previous,
                        atrConfig: { ...previous.atrConfig, multiplierSl: event.target.value }
                      }))
                    }
                  />
                </label>
                <label className={styles.field}>
                  <span className={styles.label}>止盈倍数</span>
                  <input
                    className={styles.input}
                    type="number"
                    step="0.1"
                    value={form.atrConfig.multiplierTp}
                    onChange={(event) =>
                      setForm((previous) => ({
                        ...previous,
                        atrConfig: { ...previous.atrConfig, multiplierTp: event.target.value }
                      }))
                    }
                  />
                </label>
                <label className={styles.field}>
                  <span className={styles.label}>Delta 阈值</span>
                  <input
                    className={styles.input}
                    type="number"
                    step="0.01"
                    value={form.atrConfig.deltaThreshold}
                    onChange={(event) =>
                      setForm((previous) => ({
                        ...previous,
                        atrConfig: { ...previous.atrConfig, deltaThreshold: event.target.value }
                      }))
                    }
                  />
                </label>
              </div>
            </>
          )}
        </section>

        <section className={styles.section}>
          <div className={styles.sectionHeader}>
            <h3 className={styles.sectionTitle}>仓位与亏损限制</h3>
          </div>
          <div className={styles.gridThreeCols}>
            <label className={styles.field}>
              <span className={styles.label}>净头寸上限</span>
              <input
                className={styles.input}
                type="number"
                step="1"
                value={form.positionLimit.maxNet}
                onChange={(event) =>
                  setForm((previous) => ({
                    ...previous,
                    positionLimit: { ...previous.positionLimit, maxNet: event.target.value }
                  }))
                }
              />
            </label>
            <label className={styles.field}>
              <span className={styles.label}>多头上限</span>
              <input
                className={styles.input}
                type="number"
                step="1"
                value={form.positionLimit.maxLong}
                onChange={(event) =>
                  setForm((previous) => ({
                    ...previous,
                    positionLimit: { ...previous.positionLimit, maxLong: event.target.value }
                  }))
                }
              />
            </label>
            <label className={styles.field}>
              <span className={styles.label}>空头上限</span>
              <input
                className={styles.input}
                type="number"
                step="1"
                value={form.positionLimit.maxShort}
                onChange={(event) =>
                  setForm((previous) => ({
                    ...previous,
                    positionLimit: { ...previous.positionLimit, maxShort: event.target.value }
                  }))
                }
              />
            </label>
          </div>
          <div className={styles.gridTwoCols}>
            <label className={styles.field}>
              <span className={styles.label}>未实现亏损阈值</span>
              <input
                className={styles.input}
                type="number"
                step="0.01"
                value={form.lossLimit.maxUnrealized}
                onChange={(event) =>
                  setForm((previous) => ({
                    ...previous,
                    lossLimit: { ...previous.lossLimit, maxUnrealized: event.target.value }
                  }))
                }
              />
            </label>
            <label className={styles.field}>
              <span className={styles.label}>亏损比例阈值</span>
              <input
                className={styles.input}
                type="number"
                step="0.01"
                value={form.lossLimit.maxUnrealizedPct}
                onChange={(event) =>
                  setForm((previous) => ({
                    ...previous,
                    lossLimit: { ...previous.lossLimit, maxUnrealizedPct: event.target.value }
                  }))
                }
              />
            </label>
          </div>
        </section>

        <section className={styles.section}>
          <label className={clsx(styles.field, styles.notesField)}>
            <span className={styles.label}>备注</span>
            <textarea
              className={clsx(styles.input, styles.textarea)}
              rows={3}
              value={form.notes}
              placeholder="记录风控规则说明或执行条件"
              onChange={(event) =>
                setForm((previous) => ({ ...previous, notes: event.target.value }))
              }
            />
          </label>
        </section>

        {error ? <div className={styles.error}>{error}</div> : null}

        <div className={styles.footer}>
          <button
            type="button"
            className={clsx(styles.footerButton, styles.cancelButton)}
            onClick={onClose}
            disabled={submitting}
          >
            取消
          </button>
          <button
            type="submit"
            className={clsx(styles.footerButton, styles.submitButton)}
            disabled={submitting}
          >
            {submitting ? '保存中…' : rule ? '保存修改' : '新增规则'}
          </button>
        </div>
      </form>
    </Modal>
  );
}

export default RiskRuleEditorModal;

