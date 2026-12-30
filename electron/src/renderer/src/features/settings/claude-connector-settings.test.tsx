import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, expect, it, vi } from 'vitest';
import type { ConnectorState } from './claude-connector-settings';

const mock = vi.hoisted(() => ({ apiJson: vi.fn() }));
vi.mock('sonner', () => ({ toast: { error: vi.fn(), success: vi.fn() } }));
vi.mock('@/components/bridge', () => ({ getBridge: () => null }));
vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));
vi.mock('@/lib/api/client', () => ({
  apiJson: mock.apiJson,
  describeError: (error: unknown) => String(error),
}));

import { ClaudeConnectorSettings } from './claude-connector-settings';

const base: ConnectorState = {
  enabled: false,
  listening: false,
  url: '',
  error: '',
  action_url: '',
  tailscale: { installed: true, running: true },
  drive_root: null,
  drive_root_from_env: false,
  rclone_installed: true,
};

function renderSettings() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <ClaudeConnectorSettings />
    </QueryClientProvider>,
  );
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

it('turns the connector on and shows the secret link to paste into claude.ai', async () => {
  const live = {
    ...base,
    enabled: true,
    listening: true,
    url: 'https://box.ts.net/c/secret/mcp',
  };
  mock.apiJson.mockImplementation((path: string) =>
    Promise.resolve(path === '/api/connector/enable' ? live : base),
  );
  renderSettings();
  fireEvent.click(await screen.findByRole('button', { name: /connector.enable$/ }));
  expect(await screen.findByTestId('connector-url')).toHaveTextContent(
    'https://box.ts.net/c/secret/mcp',
  );
  expect(mock.apiJson).toHaveBeenCalledWith('/api/connector/enable', { method: 'POST' });
  expect(screen.getByText('connector.url_hint')).toBeTruthy();
});

it('offers the Tailscale approval link when Funnel still needs consent', async () => {
  mock.apiJson.mockResolvedValue({
    ...base,
    enabled: true,
    listening: true,
    error: 'Tailscale needs your approval',
    action_url: 'https://login.tailscale.com/f/funnel?node=abc',
  });
  renderSettings();
  expect(await screen.findByRole('alert')).toHaveTextContent('Tailscale needs your approval');
  expect(screen.getByRole('button', { name: /connector.open_approval/ })).toBeTruthy();
});

it('saves the Drive destination and keeps Test disabled until it is saved', async () => {
  mock.apiJson.mockImplementation((path: string, init?: { body?: string }) =>
    Promise.resolve(
      path === '/api/connector/drive'
        ? { ...base, drive_root: JSON.parse(init?.body ?? '{}').drive_root }
        : base,
    ),
  );
  renderSettings();
  await screen.findByRole('button', { name: /connector.enable$/ });
  const input = screen.getByRole('textbox', { name: 'connector.drive_title' });
  fireEvent.change(input, { target: { value: 'GDrive:Studio/Audio' } });
  const test = screen.getByRole('button', { name: /connector.drive_check/ });
  expect(test).toBeDisabled();
  fireEvent.click(screen.getByRole('button', { name: 'connector.drive_save' }));
  await waitFor(() =>
    expect(mock.apiJson).toHaveBeenCalledWith('/api/connector/drive', {
      method: 'PUT',
      body: JSON.stringify({ drive_root: 'GDrive:Studio/Audio' }),
    }),
  );
  await waitFor(() => expect(test).not.toBeDisabled());
});
