import { beforeEach, describe, expect, it, vi } from 'vitest';

import { useAioPipelineStore } from '@/pages/dashboard/stores/aio-pipeline-store';
import { useImageCollectionStore } from '@/pages/dashboard/stores/image-collection-store';
import { useRegionEditorStore } from '@/pages/dashboard/stores/region-editor-store';
import type { AioTextRegion, LoadedImage } from '@/types/dashboard.types';
import { createDirectPageFile } from '@/utils/page-source';

import { executeMcpCommand, type DepsRef, type McpBridgeDeps } from './mcp-bridge.commands';

const image: LoadedImage = {
  id: 'p1',
  file: createDirectPageFile(new File(['x'], '001.png', { type: 'image/png' })),
  url: 'data:image/png;base64,AA',
  width: 800,
  height: 1200,
  rotation: 0,
  filters: {
    brightness: 0,
    contrast: 0,
    saturation: 0,
    sharpen: 0,
    levels: { black: 0, white: 255, gamma: 1 },
    grayscale: false,
    inverted: false,
  },
};

const region = (id: string, extra: Partial<AioTextRegion> = {}): AioTextRegion => ({
  id,
  bbox: [0, 0, 10, 10],
  score: 1,
  source: 'model',
  modelKey: 'det',
  recognizedText: `src-${id}`,
  translatedText: `old-${id}`,
  renderText: `old-${id}`,
  ...extra,
});

const makeDeps = (overrides: Partial<McpBridgeDeps> = {}): DepsRef => ({
  current: {
    processAIO: vi.fn(async () => {}),
    stopAioExecution: vi.fn(),
    renderAioImageToBlob: vi.fn(async () => new Blob()),
    updateAioRegionsForImage: vi.fn(),
    resolveAioStageKeyForImage: () => 'render',
    handleModeChange: vi.fn(),
    handleAioSubModeChange: vi.fn(),
    setManualStageForActiveImage: vi.fn(),
    executeManualStageForActiveImage: vi.fn(async () => {}),
    resolvedActiveId: 'p1',
    activeManualProgress: null,
    getModelEntries: () => ({}),
    ...overrides,
  },
});

beforeEach(() => {
  useImageCollectionStore.setState({ images: [image], activeId: 'p1' });
  useRegionEditorStore.setState({
    aioDetectionsByImage: {
      p1: [region('a'), region('b', { renderText: 'typed by hand' }), region('c', { locked: true })],
    },
  });
});

describe('koma_set_translations', () => {
  it('updates translations, keeps hand-edited render text and skips locked regions', async () => {
    const deps = makeDeps();
    const result = await executeMcpCommand(
      'koma_set_translations',
      {
        page_id: 'p1',
        translations: [
          { region_id: 'a', text: 'new a' },
          { region_id: 'b', text: 'new b' },
          { region_id: 'c', text: 'new c' },
          { region_id: 'zz', text: '?' },
        ],
      },
      deps,
    );

    expect(result).toEqual({
      page_id: 'p1',
      updated: ['a', 'b'],
      skipped_locked: ['c'],
      unknown_region_ids: ['zz'],
    });
    const update = vi.mocked(deps.current.updateAioRegionsForImage);
    expect(update).toHaveBeenCalledOnce();
    const [, next] = update.mock.calls[0] ?? [];
    expect(next?.[0]).toMatchObject({ translatedText: 'new a', renderText: 'new a', translatorModelKey: 'manual_edit' });
    expect(next?.[1]).toMatchObject({ translatedText: 'new b', renderText: 'typed by hand' });
    expect(next?.[2]).toMatchObject({ translatedText: 'old-c' });
  });

  it('rejects unknown pages', async () => {
    await expect(
      executeMcpCommand('koma_set_translations', { page_id: 'nope', translations: [] }, makeDeps()),
    ).rejects.toThrow('Page not found');
  });
});

describe('koma_get_workspace / koma_get_page', () => {
  it('describes pages and regions from the live stores', async () => {
    const workspace = (await executeMcpCommand('koma_get_workspace', {}, makeDeps())) as {
      pages: Array<Record<string, unknown>>;
      running: boolean;
    };
    expect(workspace.pages).toEqual([
      expect.objectContaining({ page_id: 'p1', name: '001.png', stage: 'render', regions: 3, translated: 3 }),
    ]);
    expect(workspace.running).toBe(false);

    const page = (await executeMcpCommand('koma_get_page', { page_id: 'p1' }, makeDeps())) as {
      regions: Array<Record<string, unknown>>;
    };
    expect(page.regions[1]).toEqual(
      expect.objectContaining({ region_id: 'b', translation: 'old-b', render_text: 'typed by hand' }),
    );
    expect(page.regions[2]).toEqual(expect.objectContaining({ locked: true }));
  });
});

describe('koma_set_pipeline_options', () => {
  it('validates languages and model keys before touching the store', async () => {
    await expect(
      executeMcpCommand('koma_set_pipeline_options', { target_language: 'klingon' }, makeDeps()),
    ).rejects.toThrow("Unknown target_language 'klingon'");
    await expect(
      executeMcpCommand(
        'koma_set_pipeline_options',
        { models: { getTranslations: 'not-a-model' } },
        makeDeps(),
      ),
    ).rejects.toThrow('Unknown model');
  });

  it('selects the MCP agent translator', async () => {
    const translations = useAioPipelineStore.getState().aioStageOptions.getTranslations;
    expect(translations.some((option) => option.key === 'mcp_agent')).toBe(true);
    const result = (await executeMcpCommand(
      'koma_set_pipeline_options',
      { models: { getTranslations: 'mcp_agent' } },
      makeDeps(),
    )) as { models: { getTranslations: string } };
    expect(result.models.getTranslations).toBe('mcp_agent');
  });
});

describe('koma_run_pipeline', () => {
  it('refuses when no page is open', async () => {
    useImageCollectionStore.setState({ images: [], activeId: null });
    await expect(executeMcpCommand('koma_run_pipeline', {}, makeDeps())).rejects.toThrow(
      'No pages are open',
    );
  });
});
