import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { CodeToolsStatusResponseSchema } from '@/types/schemas/codeTools.schema';

const api = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn(), post: vi.fn(), del: vi.fn() }));
vi.mock('@/api/client', () => api);

import { CodeToolsPanel } from './CodeToolsPanel';
import { SettingsModal, SETTINGS_TABS, TAB_ROUTE } from './SettingsModal';
import { useUIStore } from '@/stores/uiStore';

/** The shape server/code_tools/status.py returns (tests/test_code_tools_status.py
 *  pins the backend side of it). */
const STATUS = {
  workspace: '/Users/me/proj',
  tools: [
    {
      id: 'ruff',
      name: 'Ruff',
      powers: 'Python checks for the assistant: lsp_diagnostics, and a check after every Python file it writes',
      ok: true,
      version: '0.14.2',
      source: 'Bundled with the app',
      command: '/App/python3 -m ruff',
      reason: '',
      note: 'This workspace configures ruff (pyproject.toml), so after each write ruff also fixes what it can and formats the file.',
    },
    {
      id: 'eslint',
      name: 'ESLint',
      powers: 'JS/TS checks for the assistant: lsp_diagnostics',
      ok: false,
      version: null,
      source: "The workspace's node_modules",
      command: '',
      reason: 'This workspace has no ESLint (no node_modules/eslint at its root).',
      note: '',
    },
  ],
};

function renderPanel() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <CodeToolsPanel />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
});

describe('CodeToolsPanel', () => {
  it('the fixture matches the declared response schema', () => {
    expect(CodeToolsStatusResponseSchema.safeParse(STATUS).success).toBe(true);
  });

  it('reads the code tools status endpoint with its schema', async () => {
    api.get.mockResolvedValue(STATUS);
    renderPanel();
    await screen.findByTestId('code-tool-ruff');
    const [url, options] = api.get.mock.calls[0];
    expect(url).toBe('/api/code-tools/status');
    expect(options.schema).toBe(CodeToolsStatusResponseSchema);
  });

  it('the switch for checks on the assistant\'s code is off until the flag says on, and saves the flag', async () => {
    api.get.mockImplementation((url: string) =>
      Promise.resolve(url === '/api/feature-flags' ? { code_checks: { enabled: false } } : STATUS));
    api.put.mockResolvedValue({});
    renderPanel();
    const row = await screen.findByTestId('code-checks-toggle');
    const box = within(row).getByRole('checkbox') as HTMLInputElement;
    await waitFor(() => expect(box.disabled).toBe(false));
    expect(box.checked).toBe(false);
    fireEvent.click(box);
    await waitFor(() =>
      expect(api.put).toHaveBeenCalledWith('/api/feature-flags/code_checks', { enabled: true }));
  });

  it('shows each tool\'s state and version, with the detail behind its help tip', async () => {
    api.get.mockResolvedValue(STATUS);
    renderPanel();
    const ruff = await screen.findByTestId('code-tool-ruff');
    expect(within(ruff).getByText('Working')).toBeInTheDocument();
    expect(within(ruff).getByText('0.14.2')).toBeInTheDocument();
    // A working tool's row carries no paragraph of its own.
    expect(within(ruff).queryByRole('note')).not.toBeInTheDocument();
    const tip = within(ruff).getByRole('tooltip');
    expect(tip).toHaveTextContent(STATUS.tools[0].powers);
    expect(tip).toHaveTextContent('formats the file');
    expect(tip).toHaveTextContent('/App/python3 -m ruff');
    expect(within(ruff).getByRole('button', { name: 'Help' })).toHaveAccessibleDescription(
      /\/App\/python3 -m ruff/,
    );
  });

  it('gives the reason for a tool that does not work', async () => {
    api.get.mockResolvedValue(STATUS);
    renderPanel();
    const eslint = await screen.findByTestId('code-tool-eslint');
    expect(within(eslint).getByText('Not available')).toBeInTheDocument();
    expect(within(eslint).getByRole('note')).toHaveTextContent('This workspace has no ESLint');
  });

  it('asks for a workspace when none is connected', async () => {
    api.get.mockResolvedValue({ ...STATUS, workspace: null });
    renderPanel();
    expect(await screen.findByText(/Connect a workspace to check its own tools/)).toBeInTheDocument();
  });
});

describe('Settings routing for Code tools', () => {
  it('is a destination under Tools and automation', () => {
    expect(SETTINGS_TABS.some((t) => t.id === 'code-tools' && t.label === 'Code tools')).toBe(true);
    expect(TAB_ROUTE['code-tools']).toEqual({ rail: 'code-tools', sub: 'code-tools' });
  });

  it('opens the Code tools page', async () => {
    api.get.mockResolvedValue(STATUS);
    useUIStore.setState({ settingsOpen: true, settingsTab: 'code-tools' });
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <SettingsModal />
      </QueryClientProvider>,
    );
    expect(screen.getByRole('button', { name: /Code tools/i })).toHaveAttribute('aria-current', 'page');
    expect(await screen.findByTestId('code-tool-ruff')).toBeInTheDocument();
  });
});
