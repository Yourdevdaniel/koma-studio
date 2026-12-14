import { useEffect, useRef } from 'react';

import { buildUrl } from '@/config/api';
import {
  useDashboardPipelineActions,
  useDashboardRegionActions,
  useDashboardShellActions,
} from '@/pages/dashboard/context/DashboardActionsContext';
import { useAioPipelineStore } from '@/pages/dashboard/stores/aio-pipeline-store';
import { modelStore } from '@/stores/model-store';

import { executeMcpCommand, type McpBridgeDeps } from './mcp-bridge.commands';

interface BridgeCommand {
  readonly command_id: string;
  readonly name: string;
  readonly args: Record<string, unknown>;
}

interface PollResponse {
  readonly enabled: boolean;
  readonly commands: readonly BridgeCommand[];
}

const POLL_WAIT_SECONDS = 20;
const DISABLED_BACKOFF_MS = 5_000;
const ERROR_BACKOFF_MS = 3_000;

const delay = (ms: number, signal: AbortSignal) =>
  new Promise<void>((resolve) => {
    const timer = window.setTimeout(resolve, ms);
    signal.addEventListener('abort', () => {
      window.clearTimeout(timer);
      resolve();
    });
  });

const postJson = (path: string, body: unknown, signal?: AbortSignal) =>
  fetch(buildUrl('localUrl', path), {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
    signal,
  });

const toJsonSafe = (value: unknown): unknown => JSON.parse(JSON.stringify(value ?? null));

const getModelEntries = () => modelStore.getState().entries;

/** Collects the dashboard actions the MCP commands drive. */
function useMcpBridgeDeps(): McpBridgeDeps {
  const shell = useDashboardShellActions();
  const region = useDashboardRegionActions();
  const pipeline = useDashboardPipelineActions();
  const resolvedActiveId = shell.activeImage?.id ?? null;
  const activeManualProgress = useAioPipelineStore((state) =>
    resolvedActiveId ? (state.aioManualProgressByImage[resolvedActiveId] ?? null) : null,
  );
  return {
    processAIO: pipeline.processAIO,
    stopAioExecution: pipeline.stopAioExecution,
    renderAioImageToBlob: pipeline.renderAioImageToBlob,
    updateAioRegionsForImage: region.updateAioRegionsForImage,
    resolveAioStageKeyForImage: (imageId) =>
      pipeline.getAioImageSnapshotMeta(imageId).key ?? pipeline.getAioFallbackStageKey(),
    handleModeChange: shell.handleModeChange,
    handleAioSubModeChange: pipeline.handleAioSubModeChange,
    setManualStageForActiveImage: pipeline.setManualStageForActiveImage,
    executeManualStageForActiveImage: pipeline.executeManualStageForActiveImage,
    resolvedActiveId,
    activeManualProgress,
    getModelEntries,
  };
}

/**
 * Serves MCP project tools from inside the dashboard: long-polls the sidecar
 * for commands, runs each against the live stores/actions and posts the
 * outcome back. Renders nothing; idles cheaply while MCP is disabled.
 */
export function McpAppBridge({ enabled }: { readonly enabled: boolean }): null {
  const deps = useMcpBridgeDeps();
  const depsRef = useRef(deps);
  depsRef.current = deps;

  useEffect(() => {
    if (!enabled) return;
    const controller = new AbortController();
    const { signal } = controller;

    const run = async (command: BridgeCommand) => {
      let body: { ok: boolean; result?: unknown; error?: string };
      try {
        const result = await executeMcpCommand(command.name, command.args ?? {}, depsRef);
        body = { ok: true, result: toJsonSafe(result) };
      } catch (error) {
        body = { ok: false, error: error instanceof Error ? error.message : String(error) };
      }
      try {
        await postJson('/mcp/bridge/result', { command_id: command.command_id, ...body });
      } catch {
        // Sidecar went away; the MCP call times out on its side.
      }
    };

    void (async () => {
      while (!signal.aborted) {
        try {
          const response = await postJson(
            '/mcp/bridge/poll',
            { wait_seconds: POLL_WAIT_SECONDS },
            signal,
          );
          if (!response.ok) throw new Error(`poll HTTP ${response.status}`);
          const payload = (await response.json()) as PollResponse;
          if (!payload.enabled) {
            await delay(DISABLED_BACKOFF_MS, signal);
            continue;
          }
          // Commands run concurrently: a long stage re-run must not block
          // quick reads such as koma_get_workspace.
          for (const command of payload.commands) void run(command);
        } catch {
          if (signal.aborted) return;
          await delay(ERROR_BACKOFF_MS, signal);
        }
      }
    })();

    return () => controller.abort();
  }, [enabled]);

  return null;
}
