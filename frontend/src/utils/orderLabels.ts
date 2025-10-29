import type { OrderItem } from '@features/dashboard/types';

const AUTO_STOP_REASON_PREFIX = 'auto_stop:';

const AUTO_STOP_REASON_LABELS: Record<string, string> = {
  loss_breach: '亏损超限自动止损'
};

const normaliseOrderTag = (value: string | null | undefined): string | null => {
  if (!value) {
    return null;
  }
  const text = value.trim();
  if (!text) {
    return null;
  }
  if (text === 'reverse-position') {
    return 'reverse order';
  }
  if (text === 'close-position') {
    return 'close order';
  }
  return text;
};

export const resolveOrderSourceLabel = (order: OrderItem): string => {
  const candidates = [order.orderSource, order.source];
  for (const candidate of candidates) {
    const label = normaliseOrderTag(candidate);
    if (label) {
      return label;
    }
  }
  return '—';
};

export const resolveOrderStrategyLabel = (order: OrderItem): string => {
  const rawSource = order.orderSource ?? order.source ?? '';
  const source = typeof rawSource === 'string' ? rawSource.trim().toLowerCase() : '';
  if (source === 'risk') {
    const ruleCode = (order.ruleId ?? '').toUpperCase();
    switch (ruleCode) {
      case 'TP':
        return '风控-止盈';
      case 'TIME':
        return '风控-超时';
      case 'SL':
      default:
        return '风控-止损';
    }
  }

  const strategyName = normaliseOrderTag(order.strategyName) ?? normaliseOrderTag(order.strategy);
  if (source === 'strategy') {
    if (strategyName) {
      return `策略-${strategyName}`;
    }
    return '策略';
  }

  const candidates = [strategyName, order.ruleId, order.source, order.orderSource];
  for (const candidate of candidates) {
    const label = normaliseOrderTag(candidate);
    if (label) {
      return label;
    }
  }
  return '—';
};

const resolveAutoStopReasonLabel = (notes: OrderItem['notes']): string | null => {
  if (!notes || typeof notes !== 'string') {
    return null;
  }

  if (!notes.includes(AUTO_STOP_REASON_PREFIX)) {
    return null;
  }

  const match = notes.match(/auto_stop:([a-zA-Z0-9_-]+)/);
  if (!match) {
    return null;
  }

  const reasonCode = match[1].trim().toLowerCase();
  if (!reasonCode) {
    return '自动止损';
  }

  return AUTO_STOP_REASON_LABELS[reasonCode] ?? `自动止损(${reasonCode})`;
};

export const resolveOrderOriginLabel = (order: OrderItem): string | null => {
  const rawSource = order.orderSource ?? order.source ?? '';
  const source = typeof rawSource === 'string' ? rawSource.trim().toLowerCase() : '';

  const autoStopReasonLabel = resolveAutoStopReasonLabel(order.notes);

  if (source === 'manual' || source === 'dashboard') {
    return autoStopReasonLabel ? `Manual（${autoStopReasonLabel}）` : 'Manual';
  }

  const strategyLabel = resolveOrderStrategyLabel(order);
  const baseLabel = strategyLabel === '—' ? null : strategyLabel;

  if (!autoStopReasonLabel) {
    return baseLabel;
  }

  if (baseLabel) {
    return `${baseLabel}（${autoStopReasonLabel}）`;
  }

  return autoStopReasonLabel;
};
