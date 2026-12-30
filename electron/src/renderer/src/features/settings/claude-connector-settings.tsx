import {
  CheckIcon,
  CopyIcon,
  ExternalLinkIcon,
  FolderUpIcon,
  LoaderCircleIcon,
  PlugZapIcon,
  RefreshCwIcon,
} from 'lucide-react';
import { useEffect, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { getBridge } from '@/components/bridge';
import { apiJson, describeError } from '@/lib/api/client';
import { SettingsRow, SettingsSection } from './settings-layout';

export interface ConnectorState {
  enabled: boolean;
  listening: boolean;
  url: string;
  error: string;
  action_url: string;
  tailscale: { installed: boolean; running: boolean };
  drive_root: string | null;
  drive_root_from_env: boolean;
  rclone_installed: boolean;
}

interface DriveCheck {
  ok: boolean;
  folders?: number;
  error?: string;
}

const STATE_KEY = ['claude-connector'];
const TAILSCALE_DOWNLOAD_URL = 'https://tailscale.com/download';

function openExternal(url: string) {
  const bridge = getBridge();
  if (!bridge) {
    window.open(url, '_blank', 'noopener,noreferrer');
    return;
  }
  try {
    void Promise.resolve(bridge.files.openExternal(url)).catch((error) =>
      toast.error(describeError(error)),
    );
  } catch (error) {
    toast.error(describeError(error));
  }
}

function send<T>(path: string, method: 'POST' | 'PUT', body?: unknown): Promise<T> {
  return apiJson<T>(path, {
    method,
    ...(body === undefined ? {} : { body: JSON.stringify(body) }),
  });
}

export function ClaudeConnectorSettings() {
  const { t } = useTranslation();
  const client = useQueryClient();
  const connector = useQuery({
    queryKey: STATE_KEY,
    queryFn: ({ signal }) => apiJson<ConnectorState>('/api/connector/state', { signal }),
  });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [driveRoot, setDriveRoot] = useState('');
  const [driveBusy, setDriveBusy] = useState(false);
  const [driveMessage, setDriveMessage] = useState('');
  const [driveError, setDriveError] = useState('');
  const state = connector.data;

  useEffect(() => {
    setDriveRoot(state?.drive_root ?? '');
  }, [state?.drive_root]);

  const run = async (action: () => Promise<ConnectorState>) => {
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      client.setQueryData(STATE_KEY, await action());
    } catch (err) {
      setError(describeError(err));
    } finally {
      setBusy(false);
    }
  };

  const copy = async (value: string) => {
    try {
      await navigator.clipboard.writeText(value);
      toast.success(t('connector.copied'));
    } catch (err) {
      setError(describeError(err));
    }
  };

  const saveDrive = async () => {
    if (driveBusy) return;
    setDriveBusy(true);
    setDriveError('');
    setDriveMessage('');
    try {
      const next = await send<ConnectorState>('/api/connector/drive', 'PUT', {
        drive_root: driveRoot.trim() || null,
      });
      client.setQueryData(STATE_KEY, next);
      setDriveMessage(t('connector.drive_saved'));
    } catch (err) {
      setDriveError(describeError(err));
    } finally {
      setDriveBusy(false);
    }
  };

  const checkDrive = async () => {
    if (driveBusy) return;
    setDriveBusy(true);
    setDriveError('');
    setDriveMessage('');
    try {
      const result = await send<DriveCheck>('/api/connector/drive/check', 'POST');
      if (result.ok) setDriveMessage(t('connector.drive_check_ok', { count: result.folders ?? 0 }));
      else setDriveError(result.error || t('common.error'));
    } catch (err) {
      setDriveError(describeError(err));
    } finally {
      setDriveBusy(false);
    }
  };

  const tailscaleReady = Boolean(state?.tailscale.installed && state.tailscale.running);
  const shownError = error || state?.error || '';
  const driveDirty = driveRoot.trim() !== (state?.drive_root ?? '');

  return (
    <SettingsSection icon={PlugZapIcon} title={t('connector.title')}>
      <SettingsRow
        id="connector-enable"
        title={t('connector.enable_title')}
        description={t('connector.enable_help')}
      >
        {connector.isPending ? (
          <LoaderCircleIcon
            className="size-4 animate-spin text-muted-foreground"
            aria-label={t('common.loading')}
          />
        ) : state?.enabled ? (
          <>
            {state.url ? (
              <Badge variant="outline" className="text-emerald-500">
                <CheckIcon aria-hidden="true" />
                {t('connector.live')}
              </Badge>
            ) : (
              <Button
                size="sm"
                disabled={busy}
                onClick={() => void run(() => send('/api/connector/enable', 'POST'))}
              >
                <RefreshCwIcon aria-hidden="true" />
                {t('connector.retry')}
              </Button>
            )}
            <Button
              variant="outline"
              size="sm"
              disabled={busy}
              onClick={() => void run(() => send('/api/connector/disable', 'POST'))}
            >
              {busy ? t('connector.working') : t('connector.disable')}
            </Button>
          </>
        ) : state && !state.tailscale.installed ? (
          <Button variant="outline" size="sm" onClick={() => openExternal(TAILSCALE_DOWNLOAD_URL)}>
            <ExternalLinkIcon aria-hidden="true" />
            {t('connector.tailscale_install')}
          </Button>
        ) : (
          <Button
            size="sm"
            disabled={busy || !tailscaleReady}
            onClick={() => void run(() => send('/api/connector/enable', 'POST'))}
          >
            <PlugZapIcon aria-hidden="true" />
            {busy ? t('connector.working') : t('connector.enable')}
          </Button>
        )}
      </SettingsRow>
      {state && !tailscaleReady && !state.enabled && (
        <p className="px-4 py-3 text-xs text-muted-foreground">{t('connector.tailscale_needed')}</p>
      )}
      {state?.enabled && state.url && (
        <div className="space-y-2 px-4 py-3">
          <div className="flex flex-wrap items-center gap-2">
            <code
              data-testid="connector-url"
              className="min-w-0 flex-1 break-all rounded-md bg-muted px-2 py-1 text-xs"
            >
              {state.url}
            </code>
            <Button
              type="button"
              size="icon-sm"
              variant="ghost"
              aria-label={t('connector.copy')}
              title={t('connector.copy')}
              onClick={() => void copy(state.url)}
            >
              <CopyIcon aria-hidden="true" />
            </Button>
            <Button
              type="button"
              size="sm"
              variant="ghost"
              disabled={busy}
              onClick={() =>
                void run(async () => {
                  const next = await send<ConnectorState>('/api/connector/rotate', 'POST');
                  toast.success(t('connector.rotated'));
                  return next;
                })
              }
            >
              <RefreshCwIcon aria-hidden="true" />
              {t('connector.rotate')}
            </Button>
          </div>
          <p className="text-xs text-muted-foreground">{t('connector.url_hint')}</p>
        </div>
      )}
      {state?.enabled && state.listening && !state.url && !shownError && (
        <p className="px-4 py-3 text-xs text-muted-foreground">{t('connector.no_public_url')}</p>
      )}
      {(connector.isError || shownError) && (
        <div role="alert" className="space-y-2 px-4 py-3 text-sm text-destructive">
          <p>{shownError || t('common.error')}</p>
          {state?.action_url && (
            <Button variant="outline" size="sm" onClick={() => openExternal(state.action_url)}>
              <ExternalLinkIcon aria-hidden="true" />
              {t('connector.open_approval')}
            </Button>
          )}
        </div>
      )}
      <SettingsRow
        id="connector-drive"
        title={t('connector.drive_title')}
        description={
          state?.drive_root_from_env ? t('connector.drive_from_env') : t('connector.drive_help')
        }
      >
        <Input
          aria-label={t('connector.drive_title')}
          className="w-72"
          placeholder="GDrive:Folder/Audio"
          value={driveRoot}
          disabled={driveBusy || Boolean(state?.drive_root_from_env)}
          onChange={(event) => setDriveRoot(event.target.value)}
        />
        <Button
          size="sm"
          variant="outline"
          disabled={driveBusy || !driveDirty || Boolean(state?.drive_root_from_env)}
          onClick={() => void saveDrive()}
        >
          {t('connector.drive_save')}
        </Button>
        <Button
          size="sm"
          variant="ghost"
          disabled={driveBusy || driveDirty || !state?.drive_root}
          onClick={() => void checkDrive()}
        >
          {driveBusy ? (
            <LoaderCircleIcon aria-hidden="true" className="animate-spin" />
          ) : (
            <FolderUpIcon aria-hidden="true" />
          )}
          {t('connector.drive_check')}
        </Button>
      </SettingsRow>
      {state && !state.rclone_installed && (
        <p className="px-4 py-3 text-xs text-amber-600">{t('connector.rclone_missing')}</p>
      )}
      {(driveMessage || driveError) && (
        <p
          role={driveError ? 'alert' : 'status'}
          className={driveError ? 'px-4 py-3 text-sm text-destructive' : 'px-4 py-3 text-sm'}
        >
          {driveError || driveMessage}
        </p>
      )}
    </SettingsSection>
  );
}
