import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';

import type { ScannerFilterDefinition } from '@features/dashboard/types';

import FilterDefinitionSelector from '../FilterDefinitionSelector';

const definitions: ScannerFilterDefinition[] = [
  { key: 'percentChangeAbove', label: 'Percent Change Above', type: 'double' },
  { key: 'floatSharesBelow', label: 'Float Shares Below', type: 'integer' },
  { key: 'changePercAbove', label: 'Change Percent Above', type: 'double' },
  { key: 'changePercBelow', label: 'Change Percent Below', type: 'double' },
  {
    key: 'afterHoursChangePercAbove',
    label: 'After Hours Change Percent Above',
    type: 'double'
  }
];

describe('FilterDefinitionSelector', () => {
  it('suggests change filters when searching for "change"', async () => {
    const handleChange = vi.fn();
    render(
      <FilterDefinitionSelector
        id="test-filter-selector"
        className="input"
        definitions={definitions}
        value=""
        placeholder="选择过滤字段"
        onChange={handleChange}
        forceCombobox
      />
    );

    const input = screen.getByRole('combobox');
    const user = userEvent.setup();
    await user.click(input);
    await user.type(input, 'change');

    const option = await screen.findByText('Change Percent Above');
    expect(option).toBeInTheDocument();

    await user.click(option);
    expect(handleChange).toHaveBeenCalledWith('changePercAbove');
  });
});
