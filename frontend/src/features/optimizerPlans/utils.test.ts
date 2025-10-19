import {
  analyzeBaseParameterText,
  analyzeFeatureParameterText,
  analyzeBaseParameters,
  analyzeFeatureParameters,
  parseDateOnly
} from './usePlanRangeStats';

const assert = (condition: unknown, message: string): void => {
  if (!condition) {
    throw new Error(message);
  }
};

const parsedDate = parseDateOnly('2024-07-01');
assert(parsedDate === Date.parse('2024-07-01T00:00:00.000Z'), 'parseDateOnly should parse valid YYYY-MM-DD');
assert(parseDateOnly('2024/07/01') === null, 'parseDateOnly should reject invalid formats');

const baseTextAnalysis = analyzeBaseParameterText('{"lookback":[5,10],"window":[3]}');
assert(baseTextAnalysis.dimension === 2, 'analyzeBaseParameterText should count array dimensions');
assert(baseTextAnalysis.lengths[0] === 2 && baseTextAnalysis.lengths[1] === 1, 'analyzeBaseParameterText should capture array lengths');
assert(analyzeBaseParameterText('invalid').warnings.length > 0, 'analyzeBaseParameterText should warn on invalid JSON');

const featureTextAnalysis = analyzeFeatureParameterText('{"obi":{"depth":[1,2],"threshold":[0.1,0.2]}}');
assert(featureTextAnalysis.dimension === 2, 'analyzeFeatureParameterText should count nested parameter arrays');
assert(featureTextAnalysis.lengths.every((value) => value === 2), 'analyzeFeatureParameterText should read nested lengths');
assert(analyzeFeatureParameterText('invalid').warnings.length > 0, 'analyzeFeatureParameterText should warn on invalid JSON');

const baseAnalysis = analyzeBaseParameters({ lookback: [5, 10], window: [3] });
assert('dimension' in baseAnalysis, 'analyzeBaseParameters should return dimension field');
assert(baseAnalysis.dimension === 2, 'analyzeBaseParameters should report dimension');
assert(baseAnalysis.lengths[0] === 2 && baseAnalysis.lengths[1] === 1, 'analyzeBaseParameters should compute lengths');

const featureAnalysis = analyzeFeatureParameters({
  obi: { depth: [1, 2], threshold: [0.1, 0.2] }
});
assert(featureAnalysis.dimension === 2, 'analyzeFeatureParameters should include nested fields');
assert(featureAnalysis.lengths.length === 2, 'analyzeFeatureParameters should accumulate lengths for nested arrays');
assert(analyzeFeatureParameters({ obi: { depth: [] } }).warnings.length > 0, 'analyzeFeatureParameters should warn on empty arrays');

console.log('Optimizer plan range utilities tests passed');
