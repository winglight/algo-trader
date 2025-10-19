import type { OptimizerCombinationResult } from '@features/optimizer/types';

const downloadTextFile = (filename: string, content: string, mimeType: string): void => {
  const blob = new Blob([content], { type: mimeType });
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);
  URL.revokeObjectURL(url);
};

const formatParameters = (parameters: Record<string, unknown>): string => {
  try {
    return JSON.stringify(parameters);
  } catch (error) {
    return '';
  }
};

const sanitizeCsvValue = (value: unknown): string => {
  if (value === null || value === undefined) {
    return '';
  }
  const text = String(value);
  if (text.includes(',') || text.includes('"') || text.includes('\n')) {
    return `"${text.replace(/"/g, '""')}"`;
  }
  return text;
};

export const combinationsToCsv = (combinations: OptimizerCombinationResult[]): string => {
  const horizonKeys = Array.from(
    combinations.reduce<Set<string>>((acc, combo) => {
      Object.keys(combo.metrics.horizons ?? {}).forEach((key) => acc.add(key));
      return acc;
    }, new Set<string>())
  );
  const horizonHeaders = horizonKeys.flatMap((horizon) => [
    `horizon:${horizon}:sharpe_ratio`,
    `horizon:${horizon}:max_drawdown`,
    `horizon:${horizon}:total_return`,
    `horizon:${horizon}:score`
  ]);
  const header = [
    'index',
    'feature',
    'sharpe_ratio',
    'max_drawdown',
    'total_return',
    'score',
    ...horizonHeaders,
    'parameters'
  ];
  const rows = combinations.map((combo) => {
    const horizonValues = horizonKeys.flatMap((horizon) => {
      const metrics = combo.metrics.horizons[horizon];
      return metrics
        ? [
            String(metrics.sharpeRatio),
            String(metrics.maxDrawdown),
            String(metrics.totalReturn),
            String(metrics.score)
          ]
        : ['', '', '', ''];
    });
    const values: unknown[] = [
      combo.index,
      combo.feature ?? 'base',
      combo.metrics.sharpeRatio,
      combo.metrics.maxDrawdown,
      combo.metrics.totalReturn,
      combo.metrics.score,
      ...horizonValues,
      formatParameters(combo.parameters)
    ];
    return values.map(sanitizeCsvValue).join(',');
  });
  return [header.join(','), ...rows].join('\n');
};

export const downloadCombinationsAsJson = (
  combinations: OptimizerCombinationResult[],
  filename: string
): void => {
  const content = JSON.stringify(combinations, null, 2);
  downloadTextFile(filename, content, 'application/json');
};

export const downloadCombinationsAsCsv = (
  combinations: OptimizerCombinationResult[],
  filename: string
): void => {
  const content = combinationsToCsv(combinations);
  downloadTextFile(filename, content, 'text/csv');
};
