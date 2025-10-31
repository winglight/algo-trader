import { mapScannerFilterDefinitionEntry } from '@services/strategyApi';

const assert = (condition: unknown, message: string): void => {
  if (!condition) {
    throw new Error(message);
  }
};

(() => {
  const changeEntry = mapScannerFilterDefinitionEntry({
    key: ' changePercAbove ',
    label: 'Change % Above',
    type: 'number'
  });

  assert(changeEntry, 'change filter entry should be mapped');
  if (changeEntry) {
    assert(changeEntry.key === 'changePercAbove', 'change filter key should be preserved');
    assert(changeEntry.label === 'Change % Above', 'change filter label should be preserved');
    assert(changeEntry.type === 'number', 'change filter type should be normalised');
  }

  const afterHoursEntry = mapScannerFilterDefinitionEntry({
    identifier: 'afterHoursChangePercAbove',
    title: 'After Hours Change % Above',
    data_type: 'number'
  });

  assert(afterHoursEntry, 'after-hours change filter entry should be mapped');
  if (afterHoursEntry) {
    assert(
      afterHoursEntry.key === 'afterHoursChangePercAbove',
      'after-hours change filter key should be preserved'
    );
    assert(
      afterHoursEntry.label === 'After Hours Change % Above',
      'after-hours change filter label should be preserved'
    );
    assert(afterHoursEntry.type === 'number', 'after-hours change filter type should be normalised');
  }
})();
