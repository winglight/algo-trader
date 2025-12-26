
import { normalizeTimestampToUtc } from './src/utils/timezone';

const testCases = [
  '2025/12/26 13:21:00',
  '2025-12-26 13:21:00',
  '2025-12-26T13:21:00',
];

testCases.forEach(tc => {
  const res = normalizeTimestampToUtc(tc);
  console.log(`Input: "${tc}" -> Normalized: ${res}`);
  if (res) {
      const d = new Date(res);
      console.log(`Parsed Date (local): ${d.toString()}`);
      console.log(`Parsed Date (ISO): ${d.toISOString()}`);
  }
});
