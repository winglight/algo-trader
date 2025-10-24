const assert = (condition: unknown, message: string): void => {
  if (!condition) {
    throw new Error(message);
  }
};

import { __TESTING__ } from '../strategyApi.js';

const result = __TESTING__.mapUniqueStrategyTemplates([
  { identifier: 'MomentumStrategy', name: 'MomentumStrategy' },
  { identifier: 'MomentumStrategy ', name: 'Momentum Duplicate' },
  { identifier: 'mean_reversion', name: 'MeanReversionStrategy' },
  { identifier: 'MEAN_REVERSION', name: 'Mean Reversion Duplicate' }
]);

assert(Array.isArray(result), 'mapUniqueStrategyTemplates should return an array');
assert(result.length === 2, 'Duplicate strategy templates should be removed');
assert(
  result[0]?.id === 'MomentumStrategy' && result[1]?.id === 'mean_reversion',
  'Templates should keep the first occurrence and preserve insertion order'
);

console.log('strategyApi template mapping deduplication tests passed');
