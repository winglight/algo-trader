export const getStrategyLabel = (value: string | null | undefined): string => {
  if (typeof value !== 'string') {
    return '未指定';
  }
  const trimmed = value.trim();
  return trimmed ? trimmed : '未指定';
};
