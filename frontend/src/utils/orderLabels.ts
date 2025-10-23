import type { OrderItem } from '@features/dashboard/types';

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

export const resolveOrderOriginLabel = (order: OrderItem): string | null => {
  const rawSource = order.orderSource ?? order.source ?? '';
  const source = typeof rawSource === 'string' ? rawSource.trim().toLowerCase() : '';

  if (source === 'manual' || source === 'dashboard') {
    return 'Manual';
  }

  const strategyLabel = resolveOrderStrategyLabel(order);
  return strategyLabel === '—' ? null : strategyLabel;
};
