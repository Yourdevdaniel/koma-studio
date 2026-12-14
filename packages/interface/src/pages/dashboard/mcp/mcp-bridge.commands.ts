/**
 * Handlers for the commands the sidecar's MCP server forwards to the UI.
 *
 * Every handler acts on the same stores and dashboard actions the user drives
 * by hand, so an MCP client sees and edits exactly what is on screen. Results
 * are plain JSON; `koma_view_page` returns a base64 JPEG the server turns into
 * MCP image content.
 */
import { AIO_MANUAL_STAGE_ORDER } from '@/constants/dashboard.constants';
import {
  AIO_STAGE_KEYS,
  isStageOptionSelectable,
  SOURCE_LANGUAGE_OPTIONS,
  TARGET_LANGUAGE_OPTIONS,
  type LocalModelEntries,
} from '@/models/aioStageCatalog';
import { useAioPipelineStore } from '@/pages/dashboard/stores/aio-pipeline-store';
import type { AioStepToggles } from '@/pages/dashboard/stores/aio-pipeline-store.types';
import { useImageCollectionStore } from '@/pages/dashboard/stores/image-collection-store';
import { useRegionEditorStore } from '@/pages/dashboard/stores/region-editor-store';
import { useStatusStore } from '@/pages/dashboard/stores/status-store';
import { useUiShellStore } from '@/pages/dashboard/stores/ui-shell-store';
import type { AioStageKey } from '@/types/aioModelPresets';
import type {
  AioManualImageProgress,
  AioPipelineSnapshotKey,
  AioTextRegion,
  LoadedImage,
  SubMode,
  ToolMode,
} from '@/types/dashboard.types';
import { deriveRegionIssues } from '@/utils/region-review';

/** Dashboard actions the bridge needs; refreshed on every render. */
export interface McpBridgeDeps {
  readonly processAIO: () => Promise<void>;
  readonly stopAioExecution: () => void;
  readonly renderAioImageToBlob: (image: LoadedImage, regions: AioTextRegion[]) => Promise<Blob>;
  readonly updateAioRegionsForImage: (imageId: string, regions: AioTextRegion[]) => void;
  readonly resolveAioStageKeyForImage: (imageId: string) => AioPipelineSnapshotKey;
  readonly handleModeChange: (mode: ToolMode) => void;
  readonly handleAioSubModeChange: (subMode: SubMode) => void;
  readonly setManualStageForActiveImage: (stageIndex: number) => void;
  readonly executeManualStageForActiveImage: () => Promise<void>;
  readonly resolvedActiveId: string | null;
  readonly activeManualProgress: AioManualImageProgress | null;
  readonly getModelEntries: () => LocalModelEntries;
}

export type DepsRef = { readonly current: McpBridgeDeps };

export class McpCommandError extends Error {}

type Args = Readonly<Record<string, unknown>>;

const WAIT_STEP_MS = 50;
const START_GRACE_MS = 2_500;

const sleep = (ms: number) => new Promise<void>((resolve) => window.setTimeout(resolve, ms));

async function waitFor(predicate: () => boolean, timeoutMs: number, what: string): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  while (!predicate()) {
    if (Date.now() >= deadline) {
      throw new McpCommandError(`Timed out waiting for ${what}`);
    }
    await sleep(WAIT_STEP_MS);
  }
}

/* ── arguments ─────────────────────────────────────────────────────────── */

const stringArg = (args: Args, name: string): string => {
  const value = args[name];
  if (typeof value !== 'string' || !value.trim()) {
    throw new McpCommandError(`'${name}' is required`);
  }
  return value.trim();
};

const findPage = (pageId: string): LoadedImage => {
  const image = useImageCollectionStore.getState().images.find((img) => img.id === pageId);
  if (!image) {
    throw new McpCommandError(`Page not found: ${pageId} (see koma_get_workspace)`);
  }
  return image;
};

const isStageKey = (value: unknown): value is AioStageKey =>
  typeof value === 'string' && (AIO_STAGE_KEYS as readonly string[]).includes(value);

/* ── state readers ─────────────────────────────────────────────────────── */

/** Regions the editor shows for a page, else the most advanced snapshot. */
export function regionsForPage(pageId: string): AioTextRegion[] {
  const live = useRegionEditorStore.getState().aioDetectionsByImage[pageId];
  if (live && live.length > 0) return live;
  const snapshots = useAioPipelineStore.getState().aioPipelineSnapshots;
  for (let i = snapshots.length - 1; i >= 0; i -= 1) {
    const regions = snapshots[i]?.detectionsByImage[pageId];
    if (regions && regions.length > 0) return regions;
  }
  return live ?? [];
}

const isRunning = (): boolean =>
  Boolean(useAioPipelineStore.getState().aioAbortController) ||
  useUiShellStore.getState().processing;

const describeRegion = (region: AioTextRegion) => ({
  region_id: region.id,
  bbox: region.bbox,
  type: region.structuralType ?? null,
  ocr_text: region.recognizedText ?? '',
  translation: region.translatedText ?? '',
  ...(region.renderText !== undefined && region.renderText !== region.translatedText
    ? { render_text: region.renderText }
    : {}),
  ...(region.translationNotes?.length ? { notes: region.translationNotes } : {}),
  ...(region.locked ? { locked: true } : {}),
  ...(region.hidden ? { hidden: true } : {}),
});

/* ── read commands ─────────────────────────────────────────────────────── */

function getWorkspace(deps: McpBridgeDeps) {
  const { images, activeId } = useImageCollectionStore.getState();
  const pipeline = useAioPipelineStore.getState();
  const shell = useUiShellStore.getState();
  const report = pipeline.lastAioRunReport;
  return {
    pages: images.map((image, index) => {
      const regions = regionsForPage(image.id);
      return {
        page_id: image.id,
        index,
        name: image.file.name,
        chapter: image.chapterLabel ?? null,
        width: image.width,
        height: image.height,
        stage: deps.resolveAioStageKeyForImage(image.id),
        regions: regions.length,
        translated: regions.filter((r) => (r.translatedText ?? '').trim()).length,
      };
    }),
    active_page_id: activeId,
    mode: shell.mode,
    sub_mode: shell.subMode,
    source_language: pipeline.aioSrcLang,
    target_language: pipeline.aioTgtLang,
    models: pipeline.aioStageSelection,
    steps: pipeline.aioSteps,
    running: isRunning(),
    progress: pipeline.aioExecutionStatus,
    last_run: report
      ? {
          outcome: report.outcome,
          total_pages: report.totalPages,
          processed_pages: report.processedPages,
          failed_pages: report.failedPages,
          notices: report.notices,
        }
      : null,
    status_message: useStatusStore.getState().statusMessage,
  };
}

function getPage(deps: McpBridgeDeps, args: Args) {
  const pageId = stringArg(args, 'page_id');
  const image = findPage(pageId);
  return {
    page_id: pageId,
    name: image.file.name,
    width: image.width,
    height: image.height,
    stage: deps.resolveAioStageKeyForImage(pageId),
    regions: regionsForPage(pageId).map(describeRegion),
  };
}

async function blobToScaledJpeg(blob: Blob, maxSize: number) {
  const bitmap = await createImageBitmap(blob);
  try {
    const scale = Math.min(1, maxSize / Math.max(bitmap.width, bitmap.height));
    const width = Math.max(1, Math.round(bitmap.width * scale));
    const height = Math.max(1, Math.round(bitmap.height * scale));
    const canvas = document.createElement('canvas');
    canvas.width = width;
    canvas.height = height;
    const context = canvas.getContext('2d');
    if (!context) throw new McpCommandError('Canvas 2D context unavailable');
    context.drawImage(bitmap, 0, 0, width, height);
    const dataUrl = canvas.toDataURL('image/jpeg', 0.85);
    return {
      mime_type: 'image/jpeg',
      data_base64: dataUrl.slice(dataUrl.indexOf(',') + 1),
      width,
      height,
      source_width: bitmap.width,
      source_height: bitmap.height,
    };
  } finally {
    bitmap.close();
  }
}

async function viewPage(deps: McpBridgeDeps, args: Args) {
  const pageId = stringArg(args, 'page_id');
  const image = findPage(pageId);
  const layer = args.layer === 'original' ? 'original' : 'rendered';
  const rawMax = typeof args.max_size === 'number' ? args.max_size : 1600;
  const maxSize = Math.max(256, Math.min(2400, Math.round(rawMax)));
  const blob =
    layer === 'original'
      ? await image.file.toBlob()
      : await deps.renderAioImageToBlob(image, regionsForPage(pageId));
  return { page_id: pageId, layer, ...(await blobToScaledJpeg(blob, maxSize)) };
}

function listModels(deps: McpBridgeDeps, args: Args) {
  const options = useAioPipelineStore.getState().aioStageOptions;
  const selection = useAioPipelineStore.getState().aioStageSelection;
  const stages = isStageKey(args.stage) ? [args.stage] : AIO_STAGE_KEYS;
  const entries = deps.getModelEntries();
  return Object.fromEntries(
    stages.map((stage) => [
      stage,
      {
        selected: selection[stage],
        options: options[stage].map((option) => ({
          key: option.key,
          name: option.name,
          selectable: isStageOptionSelectable(option, entries),
          use_case: option.use_case,
        })),
      },
    ]),
  );
}

function qaReport(args: Args) {
  const { images } = useImageCollectionStore.getState();
  const wanted = Array.isArray(args.page_ids)
    ? new Set(args.page_ids.filter((id): id is string => typeof id === 'string'))
    : null;
  const target = useAioPipelineStore.getState().aioTgtLang;
  const issues = images
    .filter((image) => !wanted || wanted.has(image.id))
    .flatMap((image) => deriveRegionIssues(image.id, regionsForPage(image.id), target))
    .map((issue) => ({
      page_id: issue.imageId,
      region_id: issue.regionId,
      kind: issue.kind,
      detail: issue.detail,
    }));
  return { issue_count: issues.length, issues };
}

/* ── write commands ────────────────────────────────────────────────────── */

async function setActivePage(depsRef: DepsRef, args: Args) {
  const pageId = stringArg(args, 'page_id');
  findPage(pageId);
  useImageCollectionStore.getState().setActiveId(pageId);
  await waitFor(() => depsRef.current.resolvedActiveId === pageId, 5_000, 'the page to open');
  return { active_page_id: pageId };
}

function setTranslations(deps: McpBridgeDeps, args: Args) {
  const pageId = stringArg(args, 'page_id');
  findPage(pageId);
  if (!Array.isArray(args.translations)) {
    throw new McpCommandError("'translations' must be an array of {region_id, text}");
  }
  const wanted = new Map<string, string>();
  for (const entry of args.translations) {
    const record = entry as Record<string, unknown>;
    if (typeof record?.region_id !== 'string' || typeof record.text !== 'string') {
      throw new McpCommandError('each translation needs a string region_id and text');
    }
    wanted.set(record.region_id, record.text);
  }

  const regions = regionsForPage(pageId);
  const known = new Set(regions.map((region) => region.id));
  const updated: string[] = [];
  const skippedLocked: string[] = [];
  const next = regions.map((region) => {
    const text = wanted.get(region.id);
    if (text === undefined || text === region.translatedText) return region;
    if (region.locked) {
      skippedLocked.push(region.id);
      return region;
    }
    updated.push(region.id);
    // Same rule as a re-translation: the render text follows unless the
    // user typed a different render text by hand.
    const followRender =
      region.renderText === undefined || region.renderText === region.translatedText;
    return {
      ...region,
      translatedText: text,
      translatorModelKey: 'manual_edit',
      translationSource: null,
      ...(followRender ? { renderText: text } : {}),
    };
  });
  if (updated.length > 0) {
    deps.updateAioRegionsForImage(pageId, next);
  }
  return {
    page_id: pageId,
    updated,
    skipped_locked: skippedLocked,
    unknown_region_ids: [...wanted.keys()].filter((id) => !known.has(id)),
  };
}

function setPipelineOptions(args: Args) {
  const pipeline = useAioPipelineStore.getState();
  const changed: string[] = [];

  if (args.source_language !== undefined) {
    const value = String(args.source_language);
    if (!SOURCE_LANGUAGE_OPTIONS.some((option) => option.value === value)) {
      throw new McpCommandError(
        `Unknown source_language '${value}' (options: ${SOURCE_LANGUAGE_OPTIONS.map((o) => o.value).join(', ')})`,
      );
    }
    pipeline.setAioSrcLang(value);
    changed.push('source_language');
  }
  if (args.target_language !== undefined) {
    const value = String(args.target_language);
    if (!TARGET_LANGUAGE_OPTIONS.some((option) => option.value === value)) {
      throw new McpCommandError(
        `Unknown target_language '${value}' (options: ${TARGET_LANGUAGE_OPTIONS.map((o) => o.value).join(', ')})`,
      );
    }
    pipeline.setAioTgtLang(value);
    changed.push('target_language');
  }
  if (args.models !== undefined) {
    const models = args.models as Record<string, unknown>;
    for (const [stage, key] of Object.entries(models ?? {})) {
      if (!isStageKey(stage)) throw new McpCommandError(`Unknown stage '${stage}'`);
      if (typeof key !== 'string' || !pipeline.aioStageOptions[stage].some((o) => o.key === key)) {
        throw new McpCommandError(
          `Unknown model '${String(key)}' for ${stage} (see koma_list_models)`,
        );
      }
      pipeline.setAioStageSelection((prev) => ({ ...prev, [stage]: key }));
      changed.push(`models.${stage}`);
    }
  }
  if (args.steps !== undefined) {
    const steps = args.steps as Record<string, unknown>;
    const current = useAioPipelineStore.getState().aioSteps;
    for (const [step, enabled] of Object.entries(steps ?? {})) {
      if (!(step in current) || typeof enabled !== 'boolean') {
        throw new McpCommandError(`Invalid step '${step}'`);
      }
    }
    pipeline.setAioSteps((prev) => ({ ...prev, ...(steps as Partial<AioStepToggles>) }));
    changed.push('steps');
  }

  const after = useAioPipelineStore.getState();
  return {
    changed,
    source_language: after.aioSrcLang,
    target_language: after.aioTgtLang,
    models: after.aioStageSelection,
    steps: after.aioSteps,
  };
}

async function ensureAioMode(depsRef: DepsRef, subMode: SubMode | null): Promise<void> {
  if (useUiShellStore.getState().mode !== 'aio') {
    depsRef.current.handleModeChange('aio');
    await waitFor(() => useUiShellStore.getState().mode === 'aio', 5_000, 'the AIO workspace');
  }
  if (subMode && useUiShellStore.getState().subMode !== subMode) {
    depsRef.current.handleAioSubModeChange(subMode);
    await waitFor(() => useUiShellStore.getState().subMode === subMode, 5_000, `${subMode} mode`);
  }
  // Let the dashboard re-render so the action closures see the new state.
  await sleep(WAIT_STEP_MS * 2);
}

async function runPipeline(depsRef: DepsRef) {
  if (useImageCollectionStore.getState().images.length === 0) {
    throw new McpCommandError('No pages are open in KŌMA');
  }
  if (isRunning()) {
    throw new McpCommandError('A pipeline run is already in progress');
  }
  await ensureAioMode(depsRef, null);
  const before = useAioPipelineStore.getState().aioExecutionId;
  void depsRef.current.processAIO();
  try {
    await waitFor(
      () => isRunning() || useAioPipelineStore.getState().aioExecutionId !== before,
      START_GRACE_MS,
      'the run to start',
    );
  } catch {
    throw new McpCommandError(
      `The pipeline did not start. KŌMA says: ${useStatusStore.getState().statusMessage}`,
    );
  }
  return {
    started: true,
    pages: useImageCollectionStore.getState().images.length,
    hint: 'Poll koma_get_workspace for progress; serve koma_next_translation_job if getTranslations uses mcp_agent.',
  };
}

async function runPageStage(depsRef: DepsRef, args: Args) {
  const pageId = stringArg(args, 'page_id');
  const stage = stringArg(args, 'stage');
  findPage(pageId);
  const stageIndex = AIO_MANUAL_STAGE_ORDER.indexOf(stage as AioPipelineSnapshotKey);
  if (stageIndex < 0 || stage === 'render') {
    throw new McpCommandError(`Unknown stage '${stage}'`);
  }
  if (isRunning()) {
    throw new McpCommandError('Wait for the current run to finish (or koma_stop_pipeline)');
  }

  await ensureAioMode(depsRef, 'manual');
  await setActivePage(depsRef, { page_id: pageId });

  const progress = useAioPipelineStore.getState().aioManualProgressByImage[pageId];
  if (!progress) {
    throw new McpCommandError('This page has not been processed yet: run koma_run_pipeline first');
  }
  if (stageIndex > progress.unlockedMaxIndex) {
    throw new McpCommandError(
      `Stage ${stage} is not unlocked for this page yet (finish the earlier stages first)`,
    );
  }

  depsRef.current.setManualStageForActiveImage(stageIndex);
  await waitFor(
    () =>
      depsRef.current.activeManualProgress?.currentIndex === stageIndex &&
      depsRef.current.resolvedActiveId === pageId,
    5_000,
    'the stage to be selected',
  );

  await depsRef.current.executeManualStageForActiveImage();
  const after = useAioPipelineStore.getState().aioManualProgressByImage[pageId];
  return {
    page_id: pageId,
    stage,
    status: after?.statusByStage[stage as AioPipelineSnapshotKey] ?? 'unknown',
    status_message: useStatusStore.getState().statusMessage,
    regions: regionsForPage(pageId).length,
  };
}

async function stopPipeline(depsRef: DepsRef) {
  if (!isRunning()) return { stopped: false, reason: 'nothing is running' };
  depsRef.current.stopAioExecution();
  await waitFor(() => !isRunning(), 30_000, 'the run to stop');
  return { stopped: true };
}

/* ── dispatcher ────────────────────────────────────────────────────────── */

export async function executeMcpCommand(
  name: string,
  args: Args,
  depsRef: DepsRef,
): Promise<unknown> {
  const deps = depsRef.current;
  switch (name) {
    case 'koma_get_workspace':
      return getWorkspace(deps);
    case 'koma_get_page':
      return getPage(deps, args);
    case 'koma_view_page':
      return viewPage(deps, args);
    case 'koma_list_models':
      return listModels(deps, args);
    case 'koma_qa_report':
      return qaReport(args);
    case 'koma_set_active_page':
      return setActivePage(depsRef, args);
    case 'koma_set_translations':
      return setTranslations(deps, args);
    case 'koma_set_pipeline_options':
      return setPipelineOptions(args);
    case 'koma_run_pipeline':
      return runPipeline(depsRef);
    case 'koma_run_page_stage':
      return runPageStage(depsRef, args);
    case 'koma_stop_pipeline':
      return stopPipeline(depsRef);
    default:
      throw new McpCommandError(`Unsupported command: ${name}`);
  }
}
