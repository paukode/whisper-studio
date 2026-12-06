import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';

// The Save button of the General tab reports its outcome in the live region
// beside it: what was sent is what the status confirms, and a refused save
// says so.
const { getMock, putMock } = vi.hoisted(() => ({ getMock: vi.fn(), putMock: vi.fn() }));
vi.mock('@/api/client', () => ({ get: getMock, put: putMock, post: vi.fn() }));

import { GeneralSettings } from './GeneralSettings';

function renderSettings() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <GeneralSettings />
    </QueryClientProvider>,
  );
}

const regionInput = () => document.getElementById('cfgBedrockRegion') as HTMLInputElement;

/** The form once the stored config has seeded it. */
async function loadedForm() {
  renderSettings();
  await waitFor(() => expect(regionInput().value).toBe('eu-north-1'));
}

beforeEach(() => {
  getMock.mockReset();
  putMock.mockReset();
  getMock.mockResolvedValue({ bedrock_region: 'eu-north-1', translate_mode: 'off' });
});

describe('GeneralSettings save button', () => {
  it('confirms a save in the status region', async () => {
    putMock.mockResolvedValue({});
    await loadedForm();
    expect(screen.getByRole('status').textContent).toBe('');

    fireEvent.change(regionInput(), { target: { value: 'ap-south-1' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() => expect(screen.getByRole('status').textContent).toBe('Saved!'));
    expect(putMock).toHaveBeenCalledWith(
      '/api/config',
      expect.objectContaining({ bedrock_region: 'ap-south-1' }),
    );
  });

  it('reports a save that the server refused', async () => {
    putMock.mockRejectedValue(new Error('HTTP 500'));
    await loadedForm();

    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() => expect(screen.getByRole('status').textContent).toBe('Save failed'));
  });

  it('sends nothing and names the field when the region is blank', async () => {
    await loadedForm();

    fireEvent.change(regionInput(), { target: { value: '   ' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    expect(await screen.findByText('Bedrock region is required (e.g. us-east-1).')).toBeTruthy();
    expect(putMock).not.toHaveBeenCalled();
    expect(screen.getByRole('status').textContent).toBe('');
  });
});
