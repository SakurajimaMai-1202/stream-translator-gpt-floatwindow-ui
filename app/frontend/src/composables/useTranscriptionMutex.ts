import { watch } from 'vue';
import { ASR_ENGINE_FLAGS, getAsrEngine } from '../utils/asrCapabilities';

type TranscriptionConfig = Partial<Record<(typeof ASR_ENGINE_FLAGS)[keyof typeof ASR_ENGINE_FLAGS], boolean>>;

export function useTranscriptionMutex(getTranscription: () => TranscriptionConfig) {
  watch(getTranscription, (config) => {
    const activeFlags = Object.values(ASR_ENGINE_FLAGS).filter(flag => config?.[flag]);
    if (activeFlags.length < 2) return;
    const selected = ASR_ENGINE_FLAGS[getAsrEngine(config)];
    for (const flag of activeFlags) {
      if (flag !== selected) config[flag] = false;
    }
  }, { deep: true, immediate: true });
}
