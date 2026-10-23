/** Display precision only; API values remain unchanged for calculations/CSV. */
export function performanceNumber(value: unknown, digits = 2): string {
  if (value == null || typeof value === 'boolean' || String(value).trim() === '') return '未知';
  const number = Number(value);
  return Number.isFinite(number) ? number.toFixed(digits) : '未知';
}

export const performanceMoney = (value: unknown): string => performanceNumber(value, 3);

/** Source is minutes. Never wrap elapsed hours at 24 or fabricate missing times. */
export function performanceDuration(value: unknown): string {
  if (value == null || typeof value === 'boolean' || String(value).trim() === '') return '未知';
  const minutes = Number(value);
  if (!Number.isFinite(minutes) || minutes < 0) return '未知';
  const seconds = Math.round(minutes * 60);
  if (!Number.isSafeInteger(seconds)) return '未知';
  const pad = (part: number) => String(part).padStart(2, '0');
  return `${pad(Math.floor(seconds / 3600))}:${pad(Math.floor(seconds / 60) % 60)}:${pad(seconds % 60)}`;
}
