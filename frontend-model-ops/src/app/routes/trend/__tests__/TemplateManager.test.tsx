import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, test, vi } from 'vitest';
import { MemoryRouter } from 'react-router-dom';

import TemplateManager from '../TemplateManager';
import { RESOURCE_TEMPLATES_UPDATED_EVENT } from '../templateEvents';

const mockGet = vi.fn();
const mockPost = vi.fn();
const mockPut = vi.fn();
const mockDelete = vi.fn();

vi.mock('@services/api/client', () => ({
  modelOpsClient: {
    get: (...args: unknown[]) => mockGet(...args),
    post: (...args: unknown[]) => mockPost(...args),
    put: (...args: unknown[]) => mockPut(...args),
    delete: (...args: unknown[]) => mockDelete(...args)
  }
}));

describe('TemplateManager', () => {
  beforeEach(() => {
    mockGet.mockReset();
    mockPost.mockReset();
    mockPut.mockReset();
    mockDelete.mockReset();
  });

  test('renders templates returned from the API', async () => {
    mockGet.mockResolvedValue({
      templates: [
        {
          id: 'standard-gpu',
          name: 'Standard GPU',
          description: 'Single GPU worker',
          resources: { cpu: 8, memoryGb: 32, gpu: 1 }
        },
        {
          id: 'high-memory',
          name: 'High memory',
          description: 'CPU optimised template',
          resources: { cpu: 12, memoryGb: 64, gpu: null }
        }
      ]
    });

    render(
      <MemoryRouter>
        <TemplateManager />
      </MemoryRouter>
    );

    await waitFor(() => expect(mockGet).toHaveBeenCalledWith('resources/templates'));
    expect(await screen.findByText('Standard GPU')).toBeInTheDocument();
    expect(screen.getByText('High memory')).toBeInTheDocument();
    expect(screen.getAllByRole('button', { name: /edit/i })).toHaveLength(2);
  });

  test('creates a template and refreshes the list', async () => {
    const templatesByCall = [
      [
        {
          id: 'standard-gpu',
          name: 'Standard GPU',
          description: 'Single GPU worker',
          resources: { cpu: 8, memoryGb: 32, gpu: 1 }
        }
      ],
      [
        {
          id: 'standard-gpu',
          name: 'Standard GPU',
          description: 'Single GPU worker',
          resources: { cpu: 8, memoryGb: 32, gpu: 1 }
        },
        {
          id: 'cpu-heavy',
          name: 'CPU heavy',
          description: 'Extra CPU capacity',
          resources: { cpu: 32, memoryGb: 64, gpu: null }
        }
      ]
    ];
    let callIndex = 0;

    mockGet.mockImplementation(() => {
      const response = templatesByCall[Math.min(callIndex, templatesByCall.length - 1)];
      callIndex += 1;
      return Promise.resolve({ templates: response });
    });
    mockPost.mockResolvedValue({});
    const dispatchSpy = vi.spyOn(window, 'dispatchEvent');

    render(
      <MemoryRouter>
        <TemplateManager />
      </MemoryRouter>
    );

    await waitFor(() => expect(mockGet).toHaveBeenCalledWith('resources/templates'));

    const idInput = screen.getByLabelText('Identifier');
    const nameInput = screen.getByLabelText('Name');
    const descriptionInput = screen.getByLabelText('Description');
    const cpuInput = screen.getByLabelText('CPU cores');
    const memoryInput = screen.getByLabelText('Memory (GB)');
    const gpuInput = screen.getByLabelText('GPU devices');

    const user = userEvent.setup();
    await user.type(idInput, 'cpu-heavy');
    await user.type(nameInput, 'CPU heavy');
    await user.type(descriptionInput, 'Extra CPU capacity');
    await user.type(cpuInput, '32');
    await user.type(memoryInput, '64');
    await user.type(gpuInput, '0');

    await user.click(screen.getByRole('button', { name: /create template/i }));

    expect(mockPost).toHaveBeenCalledWith('resources/templates', {
      id: 'cpu-heavy',
      name: 'CPU heavy',
      description: 'Extra CPU capacity',
      resources: { cpu: 32, memoryGb: 64, gpu: 0 }
    });
    expect(dispatchSpy).toHaveBeenCalledWith(expect.objectContaining({ type: RESOURCE_TEMPLATES_UPDATED_EVENT }));

    await waitFor(() => {
      const calls = mockGet.mock.calls.filter(([path]) => path === 'resources/templates');
      expect(calls.length).toBeGreaterThanOrEqual(2);
    });
    expect(await screen.findByText('CPU heavy')).toBeInTheDocument();

    dispatchSpy.mockRestore();
  });

  test('updates an existing template', async () => {
    mockGet.mockResolvedValue({
      templates: [
        {
          id: 'standard-gpu',
          name: 'Standard GPU',
          description: 'Single GPU worker',
          resources: { cpu: 8, memoryGb: 32, gpu: 1 }
        }
      ]
    });
    mockPut.mockResolvedValue({});
    const dispatchSpy = vi.spyOn(window, 'dispatchEvent');

    render(
      <MemoryRouter>
        <TemplateManager />
      </MemoryRouter>
    );
    await waitFor(() => expect(mockGet).toHaveBeenCalledWith('resources/templates'));

    const user = userEvent.setup();
    await user.click(screen.getByRole('button', { name: /edit/i }));
    const nameInput = screen.getByLabelText('Name');
    const cpuInput = screen.getByLabelText('CPU cores');
    const gpuInput = screen.getByLabelText('GPU devices');

    await user.clear(nameInput);
    await user.type(nameInput, 'Balanced GPU');
    await user.clear(cpuInput);
    await user.type(cpuInput, '10');
    await user.clear(gpuInput);
    await user.type(gpuInput, '2');

    await user.click(screen.getByRole('button', { name: /update template/i }));

    expect(mockPut).toHaveBeenCalledWith('resources/templates/standard-gpu', {
      name: 'Balanced GPU',
      description: 'Single GPU worker',
      resources: { cpu: 10, memoryGb: 32, gpu: 2 }
    });
    expect(dispatchSpy).toHaveBeenCalledWith(expect.objectContaining({ type: RESOURCE_TEMPLATES_UPDATED_EVENT }));

    dispatchSpy.mockRestore();
  });

  test('deletes a template and refreshes the grid', async () => {
    const templatesByCall = [
      [
        {
          id: 'standard-gpu',
          name: 'Standard GPU',
          description: 'Single GPU worker',
          resources: { cpu: 8, memoryGb: 32, gpu: 1 }
        },
        {
          id: 'transient',
          name: 'Transient',
          description: 'Temporary template',
          resources: { cpu: 4, memoryGb: 16, gpu: null }
        }
      ],
      [
        {
          id: 'standard-gpu',
          name: 'Standard GPU',
          description: 'Single GPU worker',
          resources: { cpu: 8, memoryGb: 32, gpu: 1 }
        }
      ]
    ];
    let callIndex = 0;

    mockGet.mockImplementation(() => {
      const response = templatesByCall[Math.min(callIndex, templatesByCall.length - 1)];
      callIndex += 1;
      return Promise.resolve({ templates: response });
    });
    mockDelete.mockResolvedValue(undefined);
    const dispatchSpy = vi.spyOn(window, 'dispatchEvent');

    render(
      <MemoryRouter>
        <TemplateManager />
      </MemoryRouter>
    );
    await waitFor(() => expect(mockGet).toHaveBeenCalledWith('resources/templates'));

    const deleteButton = screen.getAllByRole('button', { name: /delete/i })[1];
    const user = userEvent.setup();
    await user.click(deleteButton);

    expect(mockDelete).toHaveBeenCalledWith('resources/templates/transient');
    expect(dispatchSpy).toHaveBeenCalledWith(expect.objectContaining({ type: RESOURCE_TEMPLATES_UPDATED_EVENT }));

    await waitFor(() => {
      const rows = screen.getAllByRole('row');
      const names = rows.map((row) => row.textContent ?? '');
      expect(names.some((name) => name.includes('Transient'))).toBe(false);
    });

    dispatchSpy.mockRestore();
  });
});
