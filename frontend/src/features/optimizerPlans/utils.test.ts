import { getStrategyLabel } from './utils';

if (getStrategyLabel('') !== '未指定') {
  throw new Error('空字符串策略应回退到默认标签');
}

if (getStrategyLabel(' trend ') !== 'trend') {
  throw new Error('应返回去除首尾空白的策略标签');
}

if (getStrategyLabel(undefined) !== '未指定') {
  throw new Error('未提供策略时应展示默认标签');
}
