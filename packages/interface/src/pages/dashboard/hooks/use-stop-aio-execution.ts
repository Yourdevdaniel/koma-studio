import { useCallback } from 'react';

import { useI18n } from '@/i18n';
import { useAioPipelineStore } from '@/pages/dashboard/stores/aio-pipeline-store';

/** Stop button action for the AIO pipeline, with its localized status lines. */
export function useStopAioExecution(totalImages: number, isDesktopRuntime: boolean): () => void {
  const { t } = useI18n();
  return useCallback(() => {
    useAioPipelineStore.getState().stopAioExecution({
      stopping: t('dashboard.aio.stopping'),
      abortedByUser: t('dashboard.aio.abortedByUser'),
      restartSucceeded: t('dashboard.aio.abortedMiniBackendRestarted'),
      restartFailed: t('dashboard.aio.abortedMiniBackendRestartFailed'),
      totalImages,
      isDesktopRuntime,
    });
  }, [isDesktopRuntime, t, totalImages]);
}
