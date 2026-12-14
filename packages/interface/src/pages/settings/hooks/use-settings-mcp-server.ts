import { useCallback, useEffect, useState } from 'react';

import { buildUrl } from '@/config/api';

/**
 * The sidecar owns the MCP server state (persisted in its app data folder);
 * this hook only mirrors it. The endpoint port changes on every launch, so the
 * value shown comes from the backend, never from a constant.
 */
export interface McpServerConfig {
  readonly enabled: boolean;
  readonly endpoint: string | null;
  readonly clientCommand: string | null;
  readonly appConnected: boolean;
  readonly clientLastSeenSecondsAgo: number | null;
}

export interface UseSettingsMcpServerReturn {
  readonly mcpEnabled: boolean;
  readonly mcpEndpoint: string;
  readonly mcpClientCommand: string;
  readonly mcpClientConnected: boolean;
  readonly toggleMcpEnabled: (enabled: boolean) => void;
}

const CLIENT_RECENT_SECONDS = 120;
/** Pre-sidecar builds only kept the toggle here; migrated once, then dropped. */
const LEGACY_STORAGE_KEY = 'koma.mcpServer.enabled';
const STATUS_REFRESH_MS = 5_000;

const asRecord = (value: unknown): Record<string, unknown> =>
  typeof value === 'object' && value !== null ? (value as Record<string, unknown>) : {};

export const parseMcpServerConfig = (payload: unknown): McpServerConfig => {
  const data = asRecord(payload);
  const seen = data.client_last_seen_seconds_ago;
  return {
    enabled: data.enabled === true,
    endpoint: typeof data.endpoint === 'string' ? data.endpoint : null,
    clientCommand: typeof data.client_command === 'string' ? data.client_command : null,
    appConnected: data.app_connected === true,
    clientLastSeenSecondsAgo: typeof seen === 'number' ? seen : null,
  };
};

const takeLegacyEnabledFlag = (): boolean => {
  try {
    const legacy = window.localStorage.getItem(LEGACY_STORAGE_KEY);
    window.localStorage.removeItem(LEGACY_STORAGE_KEY);
    return legacy === 'true';
  } catch {
    return false;
  }
};

const fetchMcpConfig = async (init?: RequestInit): Promise<McpServerConfig> => {
  const response = await fetch(buildUrl('localUrl', '/mcp/config'), init);
  if (!response.ok) {
    throw new Error(`MCP config HTTP ${response.status}`);
  }
  return parseMcpServerConfig(await response.json());
};

const postMcpEnabled = (enabled: boolean): Promise<McpServerConfig> =>
  fetchMcpConfig({
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ enabled }),
  });

export const useSettingsMcpServer = (): UseSettingsMcpServerReturn => {
  const [config, setConfig] = useState<McpServerConfig | null>(null);

  useEffect(() => {
    let cancelled = false;
    let migrated = false;
    const refresh = () => {
      fetchMcpConfig()
        .then((next) => {
          if (!migrated) {
            migrated = true;
            if (!next.enabled && takeLegacyEnabledFlag()) return postMcpEnabled(true);
          }
          return next;
        })
        .then((next) => {
          if (!cancelled) setConfig(next);
        })
        .catch(() => {
          // Sidecar not running yet: keep the last known state.
        });
    };
    refresh();
    const timer = window.setInterval(refresh, STATUS_REFRESH_MS);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, []);

  const toggleMcpEnabled = useCallback((nextEnabled: boolean) => {
    setConfig((prev) => (prev ? { ...prev, enabled: nextEnabled } : prev));
    postMcpEnabled(nextEnabled)
      .then(setConfig)
      .catch(() => {
        setConfig((prev) => (prev ? { ...prev, enabled: !nextEnabled } : prev));
      });
  }, []);

  const clientSeen = config?.clientLastSeenSecondsAgo ?? null;

  return {
    mcpEnabled: config?.enabled ?? false,
    mcpEndpoint: config?.endpoint ?? '',
    mcpClientCommand: config?.clientCommand ?? '',
    mcpClientConnected: clientSeen !== null && clientSeen < CLIENT_RECENT_SECONDS,
    toggleMcpEnabled,
  };
};
