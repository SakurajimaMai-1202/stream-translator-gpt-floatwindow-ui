<script setup lang="ts">
import { asrModelLabel } from '../utils/asrModelLabels';
import HomeHeaderStatus from '../components/home/HomeHeaderStatus.vue';
import HomeUpdateNotice from '../components/home/HomeUpdateNotice.vue';
import HomeFfmpegNotice from '../components/home/HomeFfmpegNotice.vue';
import HomeReadinessNotice from '../components/home/HomeReadinessNotice.vue';
import HomeConfigWarnings from '../components/home/HomeConfigWarnings.vue';
import HomeErrorNotice from '../components/home/HomeErrorNotice.vue';
import HomeStatusNotice from '../components/home/HomeStatusNotice.vue';
import HomeAudioSource from '../components/home/HomeAudioSource.vue';
import HomeSessionPresets from '../components/home/HomeSessionPresets.vue';
import HomeLanguageSettings from '../components/home/HomeLanguageSettings.vue';
import HomeModelDownload from '../components/home/HomeModelDownload.vue';
import HomeDesktopActions from '../components/home/HomeDesktopActions.vue';
import HomeLocalLlm from '../components/home/HomeLocalLlm.vue';
import HomeSubtitleWindow from '../components/home/HomeSubtitleWindow.vue';
import HomeLogs from '../components/home/HomeLogs.vue';
import HomeSharing from '../components/home/HomeSharing.vue';
import HomeMobileActions from '../components/home/HomeMobileActions.vue';
import { writeTextToClipboard } from '../composables/home/homeClipboard';
import { provideHomeContext, type WindowWithPyQt } from '../composables/home/homeContext';
import { ref, computed, onMounted, onBeforeUnmount, onUnmounted, watch, nextTick } from 'vue';
import { useRouter } from 'vue-router';
import { useTranslationStore } from '../stores/translation';
import { useLlamaStore } from '../stores/llama';
import { llamaApi } from '../services/llamaApi';
import { useInterfaceModeStore } from '../stores/interfaceMode';
import { simpleAsrModel } from '../utils/simpleAsr';
import { sameLanguage } from '../utils/languageIdentity';
import { usesExternalFamilyEndpoint } from '../utils/translationFamily';
import { useModelDownloadStore } from '../stores/modelDownload';
import { translationApi, configApi, readinessApi, restoreAudioSource, runtimeApi, serverApi, systemApi, type AppUpdateStatus, type AudioSource, type AudioDevice, type ProcessAudioTarget, type Config, type FfmpegCheckResult, type ModelComputeBackend, type ModelEngine, type CpuAsrBenchmarkResult, type SourceCheckResult } from '../services/api';
import { acquireSyncEventSource, releaseSyncEventSource } from '../composables/sharedSyncSource';
import { useAppSyncEvents } from '../composables/useAppSyncEvents';
import type { JaPunctAddonStatus } from '../services/api';
import {
  coerceLanguageForModel, COHERE_MODEL_IDS, CPU_ONLY_PARAKEET_MODELS,
  DEFAULT_GEMINI_ASR_MODEL, REMOTE_ASR_ENGINES,
  COHERE_2B_MODEL_ID, COHERE_NANO_MODEL_ID, HAAS_MODEL_ID, LOCAL_ASR_ENGINES, PARAKEET_V3_MODEL_ID, QWEN_ASR_MODELS, getAsrEngine, migrateAsrSettings,
} from '../utils/asrCapabilities';

const router = useRouter();
const interfaceMode = useInterfaceModeStore();
const store = useTranslationStore();
const llamaStore = useLlamaStore();
const modelDownloadStore = useModelDownloadStore();

// 公開端口（分享用）
const publicPort = ref(8765);
const publicServerRunning = ref<boolean>(true);
const publicServerError = ref<string>('');
const lanAddresses = ref<string[]>([]);
const selectedLanHost = ref<string>('');
const isLoopbackHost = ['127.0.0.1', 'localhost', '::1', '[::1]'].includes(location.hostname);
const activeCopyPath = ref<string | null>(null);
const subtitleSharingEnabled = ref(true);
const subtitleSharingStatusKnown = ref(false);
const isUpdatingSubtitleSharing = ref(false);
const ffmpegStatus = ref<FfmpegCheckResult | null>(null);
const ffmpegWarningDismissed = ref(false);
const availableAppUpdate = ref<AppUpdateStatus | null>(null);
const appUpdateNoticeDismissed = ref(false);
const APP_UPDATE_CHECKED_KEY = 'stream-translator-app-update-checked';

const showFfmpegWarning = computed(() => {
  return !!ffmpegStatus.value && !ffmpegStatus.value.available && !ffmpegWarningDismissed.value;
});

async function checkAppUpdateOnceAfterStartup() {
  if (sessionStorage.getItem(APP_UPDATE_CHECKED_KEY) === '1') return;
  sessionStorage.setItem(APP_UPDATE_CHECKED_KEY, '1');
  try {
    const status = await runtimeApi.checkAppUpdate();
    if (status.status === 'available' && status.available) availableAppUpdate.value = status;
  } catch (error) {
    // The startup check is informational; manual checking remains available.
    console.warn('[HomeView] automatic update check failed:', error);
  }
}

function openAppUpdateSettings() {
  router.push({ path: '/settings', query: { tab: 'general' } });
}

async function fetchPublicPort() {
  try {
    const data = await serverApi.getInfo();
    subtitleSharingStatusKnown.value = true;
    if (data.public_port) publicPort.value = data.public_port;
    publicServerRunning.value = data.public_server_running ?? true;
    publicServerError.value = data.public_server_error ?? '';
    lanAddresses.value = data.lan_addresses ?? [];
    if (!lanAddresses.value.includes(selectedLanHost.value)) {
      const preferred = lanAddresses.value.find(ip => ip.startsWith('192.168.'))
        || lanAddresses.value.find(ip => ip.startsWith('10.'))
        || lanAddresses.value[0]
        || '';
      selectedLanHost.value = preferred;
    }
    if (typeof data.enable_subtitle_sharing === 'boolean') {
      subtitleSharingEnabled.value = data.enable_subtitle_sharing;
    }
  } catch {
    subtitleSharingStatusKnown.value = false;
  }
}

async function checkSystemDependencies() {
  try {
    const result = await systemApi.checkDependencies();
    ffmpegStatus.value = result.ffmpeg;
    if (!result.ffmpeg.available) {
      addLog('⚠️ 未偵測到 ffmpeg，部分音訊處理功能可能無法正常運作');
    }
  } catch {}
}
function getPublicBase() {
  const lanHost = selectedLanHost.value || lanAddresses.value[0];
  const host = isLoopbackHost && lanHost ? lanHost : location.hostname;
  const urlHost = host.includes(':') && !host.startsWith('[') ? `[${host}]` : host;
  return `http://${urlHost}:${publicPort.value}`;
}

async function copyLink(path: string) {
  if (!subtitleSharingEnabled.value) {
    store.errorMessage = '字幕分享功能目前已關閉';
    return;
  }

  const fullUrl = `${getPublicBase()}${path}`;
  const copied = await writeTextToClipboard(fullUrl);

  if (copied) {
    activeCopyPath.value = path;
    store.statusMessage = '已複製分享連結';
    setTimeout(() => {
      activeCopyPath.value = null;
      if (store.statusMessage === '已複製分享連結') {
        store.statusMessage = '';
      }
    }, 2000);
    return;
  }

  store.errorMessage = '複製失敗，請手動複製連結';
  window.prompt('請複製此連結：', fullUrl);
}

async function toggleSubtitleSharing() {
  if (isUpdatingSubtitleSharing.value) return;

  isUpdatingSubtitleSharing.value = true;
  const nextValue = !subtitleSharingEnabled.value;

  try {
    const currentServerConfig = store.config.server || {};
    await configApi.updateSection('server', {
      ...currentServerConfig,
      public_port: publicPort.value,
      enable_subtitle_sharing: nextValue,
    });

    await store.loadConfig();
    subtitleSharingEnabled.value = !!store.config.server?.enable_subtitle_sharing;
    addLog(`字幕分享已${subtitleSharingEnabled.value ? '啟用' : '關閉'}`);
    store.statusMessage = `字幕分享已${subtitleSharingEnabled.value ? '啟用' : '關閉'}`;
    setTimeout(() => {
      if (store.statusMessage === `字幕分享已${subtitleSharingEnabled.value ? '啟用' : '關閉'}`) {
        store.statusMessage = '';
      }
    }, 3000);
  } catch (error: any) {
    store.errorMessage = `更新字幕分享設定失敗: ${error.message}`;
    addLog(`❌ 更新字幕分享設定失敗: ${error.message}`);
  } finally {
    isUpdatingSubtitleSharing.value = false;
  }
}

// 基本控制
const urlInput = ref('');
const urlInputRef = ref<HTMLInputElement | null>(null);
const localFileInputRef = ref<HTMLInputElement | null>(null);
const isLoading = ref(false);
const isPreparingAsrModel = ref(false);

watch(
  () => store.isRunning && store.asrReady,
  (ready) => {
    (window as WindowWithPyQt).pyqt?.updateNativeRecordingState?.(ready);
  },
  { immediate: true }
);

// 音訊來源選擇
const audioSource = ref<AudioSource>('url');
const availableDevices = ref<AudioDevice[]>([]);
const selectedDeviceIndex = ref<number | null>(null);
const isLoadingDevices = ref(false);
const sourceCheck = ref<SourceCheckResult | null>(null);
const isCheckingSource = ref(false);
const sourceControlsLocked = computed(() => store.isRunning || isLoading.value || isPreparingAsrModel.value || isCheckingSource.value);
const processAudioTargets = ref<ProcessAudioTarget[]>([]);
const selectedProcessTargetKey = ref<string | number | null>(null);
const processAudioSupported = ref(false);
const processAudioMessage = ref('請重新整理視窗清單。');
const isLoadingProcessTargets = ref(false);
const processTargetKey = (target: ProcessAudioTarget) => `${target.window_handle}:${target.process_id}:${target.process_start_time}`;
const selectedProcessTarget = computed(() => processAudioTargets.value.find(target => processTargetKey(target) === selectedProcessTargetKey.value));

async function loadProcessAudioTargets() {
  if (store.isRunning || isLoadingProcessTargets.value) return;
  isLoadingProcessTargets.value = true;
  try {
    const result = await readinessApi.getProcessAudioTargets();
    processAudioSupported.value = result.supported;
    processAudioMessage.value = result.message;
    processAudioTargets.value = result.supported ? result.targets : [];
    if (!selectedProcessTarget.value) selectedProcessTargetKey.value = null;
  } catch (error: any) {
    processAudioSupported.value = false;
    processAudioTargets.value = [];
    selectedProcessTargetKey.value = null;
    processAudioMessage.value = error?.response?.data?.detail || error?.message || '無法讀取視窗清單，請重新整理。';
  } finally { isLoadingProcessTargets.value = false; }
}

// A test result describes the source it ran on; any change to the source makes it stale.
watch([selectedProcessTargetKey, urlInput, selectedDeviceIndex], () => { sourceCheck.value = null; });

// 模型選擇
const qwen3AsrModels = [
  { value: 'Qwen/Qwen3-ASR-1.7B', label: asrModelLabel('Qwen/Qwen3-ASR-1.7B') },
  { value: 'Qwen/Qwen3-ASR-0.6B', label: asrModelLabel('Qwen/Qwen3-ASR-0.6B') },
];
const parakeetModels = [
  { value: 'nvidia/parakeet-tdt-0.6b-v3', label: asrModelLabel('nvidia/parakeet-tdt-0.6b-v3') },
  { value: HAAS_MODEL_ID, label: asrModelLabel(HAAS_MODEL_ID) },
  ...COHERE_MODEL_IDS.map(value => ({ value, label: asrModelLabel(value) })),
];
const parakeetLanguageForModel = (modelId: string) => {
  if (COHERE_MODEL_IDS.includes(modelId)) {
    return coerceLanguageForModel(runtimeCapabilities.value?.asr_model_capabilities, modelId, selectedInputLanguage.value);
  }
  if (modelId === 'nvidia/parakeet-tdt-0.6b-v3') return 'auto';
  return 'ja';
};

const selectedAsrModelId = computed(() => {
  if (selectedTranscriptionEngine.value === 'qwen3-asr') return selectedQwen3AsrModel.value;
  if (selectedTranscriptionEngine.value === 'sensevoice') return selectedSenseVoiceModel.value;
  if (selectedTranscriptionEngine.value === 'parakeet-ctc-ja') return selectedParakeetModel.value;
  if (selectedTranscriptionEngine.value === 'gemini-api') return selectedGeminiTranscriptionModel.value;
  return selectedOpenAiTranscriptionModel.value;
});
const selectedAsrCapability = computed(() =>
  runtimeCapabilities.value?.asr_model_capabilities?.find(
    (item) => item.model_id === selectedAsrModelId.value
  )
);

// 選擇的值
const selectedTranscriptionEngine = ref('qwen3-asr');
const selectedAsrComputeBackend = ref('auto');
const selectedQwen3AsrModel = ref('Qwen/Qwen3-ASR-1.7B');  // 🆕 新增: Qwen3-ASR 模型
const selectedSenseVoiceModel = ref('iic/SenseVoiceSmall');
const selectedParakeetModel = ref(PARAKEET_V3_MODEL_ID);
const NO_PUNCTUATION_JA_MODELS = new Set<string>();
const jaPunctStatus = ref<JaPunctAddonStatus | null>(null);
const jaPunctDismissedKey = 'fw_ja_punct_reminder_dismissed';
const jaPunctDismissed = ref(false);
try {
  jaPunctDismissed.value = sessionStorage.getItem(jaPunctDismissedKey) === 'true';
} catch {
  // Session storage may be unavailable.
}
const jaPunctRequestPending = ref(false);
const jaPunctError = ref('');
const jaPunctErrorFallback = '無法安裝日文標點模型，請再試一次。';
let jaPunctPoll: ReturnType<typeof setInterval> | undefined;
let jaPunctUnmounted = false;
let jaPunctStatusLoading = false;
let jaPunctInstallAttempt = 0;

const jaPunctBusy = computed(() => !jaPunctStatus.value?.installed &&
  (jaPunctStatus.value?.state === 'downloading' || jaPunctStatus.value?.state === 'installing'));
const selectedModelNeedsJaPunctuation = computed(() =>
  selectedTranscriptionEngine.value === 'parakeet-ctc-ja' &&
  NO_PUNCTUATION_JA_MODELS.has(selectedParakeetModel.value)
);
const showJaPunctReminder = computed(() =>
  selectedModelNeedsJaPunctuation.value &&
  store.config.translation?.ja_punct_enabled !== false &&
  jaPunctStatus.value !== null && !jaPunctStatus.value.installed &&
  (!jaPunctDismissed.value || jaPunctBusy.value)
);
const jaPunctMessage = computed(() => {
  if (jaPunctRequestPending.value) return '正在啟動下載…';
  if (jaPunctStatus.value?.state === 'installing') return '安裝中…';
  if (jaPunctStatus.value?.state === 'downloading') {
    return `下載標點模型中 ${Math.round(jaPunctStatus.value.progress * 100)}%…`;
  }
  return jaPunctError.value || (jaPunctStatus.value?.state === 'error'
    ? jaPunctStatus.value.error || jaPunctErrorFallback : '');
});

function dismissJaPunctReminder() {
  jaPunctDismissed.value = true;
  try {
    sessionStorage.setItem(jaPunctDismissedKey, 'true');
  } catch {
    // Keep the dismissal for this Home view if session storage is unavailable.
  }
}

async function refreshJaPunctStatus() {
  if (jaPunctUnmounted || jaPunctStatusLoading || jaPunctRequestPending.value) return;
  const installAttempt = jaPunctInstallAttempt;
  jaPunctStatusLoading = true;
  try {
    const status = await runtimeApi.getJaPunctAddonStatus();
    if (!jaPunctUnmounted && installAttempt === jaPunctInstallAttempt) {
      jaPunctStatus.value = status;
      if (jaPunctBusy.value || status.installed) jaPunctError.value = '';
    }
  } catch {
    // Keep the last status during transient connection failures.
  } finally {
    jaPunctStatusLoading = false;
  }
}

async function installJaPunctAddon() {
  if (jaPunctRequestPending.value || jaPunctBusy.value) return;
  jaPunctInstallAttempt++;
  jaPunctRequestPending.value = true;
  jaPunctError.value = '';
  try {
    const status = await runtimeApi.installJaPunctAddon();
    if (!jaPunctUnmounted) jaPunctStatus.value = status;
  } catch (error: any) {
    const detail = error?.response?.data?.detail;
    jaPunctError.value = typeof detail === 'string' && detail
      ? detail : jaPunctStatus.value?.error || jaPunctErrorFallback;
  } finally {
    jaPunctRequestPending.value = false;
  }
}

watch(jaPunctBusy, (busy) => {
  clearInterval(jaPunctPoll);
  jaPunctPoll = busy ? setInterval(refreshJaPunctStatus, 1000) : undefined;
});
onUnmounted(() => {
  jaPunctUnmounted = true;
  clearInterval(jaPunctPoll);
});

const selectedOpenAiTranscriptionModel = ref('whisper-1');
const selectedGeminiTranscriptionModel = ref<string>(DEFAULT_GEMINI_ASR_MODEL);
const selectedInputLanguage = ref('auto');
const selectedOutputLanguage = ref('Traditional Chinese');
const selectedBackend = ref('gpt');
const externalFamilyEndpoint = computed(() => usesExternalFamilyEndpoint({
  ...store.config.translation, backend: selectedBackend.value,
}));
const translationEnabled = ref(true);  // 🔧 新增: 翻譯開關
const sameLanguageSelected = computed(() => sameLanguage(
  !interfaceMode.isSimple && selectedTranscriptionEngine.value === 'parakeet-ctc-ja'
    ? parakeetLanguageForModel(selectedParakeetModel.value) : selectedInputLanguage.value,
  selectedOutputLanguage.value,
));
const effectiveTranslationEnabled = computed(() => translationEnabled.value && !sameLanguageSelected.value);
const selectedDownloadEngine = computed<ModelEngine | null>(() => {
  if (LOCAL_ASR_ENGINES.includes(selectedTranscriptionEngine.value)) {
    return selectedTranscriptionEngine.value as ModelEngine;
  }
  return null;
});
const selectedModelComputeBackend = computed<ModelComputeBackend>(() =>
  store.runtimeStatus?.profile === 'cpu' || selectedAsrComputeBackend.value === 'cpu'
    || (selectedAsrComputeBackend.value !== 'gpu' && store.runtimeStatus?.effective_asr_compute_backend === 'cpu') ? 'cpu' : 'gpu'
);
const selectedAsrDownloadTask = computed(() => selectedDownloadEngine.value
  ? modelDownloadStore.getTask(selectedDownloadEngine.value, selectedAsrModelId.value, selectedModelComputeBackend.value)
  : undefined
);
const selectedAsrModelDownloaded = computed(() => !selectedDownloadEngine.value || modelDownloadStore.isDownloaded(
  selectedDownloadEngine.value,
  selectedAsrModelId.value,
  selectedModelComputeBackend.value,
));
// The source test is optional: a chosen source counts as ready unless a test failed.
const audioSourceChosen = computed(() => {
  if (audioSource.value === 'url') return !!urlInput.value.trim();
  if (audioSource.value === 'process_audio') return !!selectedProcessTarget.value;
  // No device picked means the system default device, which Start accepts.
  return true;
});
const translationReadinessItem = computed(() => {
  if (!effectiveTranslationEnabled.value || selectedBackend.value === 'none' || externalFamilyEndpoint.value) return null;

  const label = '翻譯服務';
  if (selectedBackend.value === 'llama' || selectedBackend.value === 'localllm') {
    const ready = Boolean(llamaStore.currentModel || llamaStore.selectedModelPath);
    return {
      label,
      status: ready ? 'ready' : 'pending',
      detail: ready
        ? '已選擇本機翻譯模型'
        : '尚未選擇本機翻譯模型，請前往「本地翻譯」下載或選擇 GGUF 模型，或先關閉翻譯只看原文。',
    };
  }

  if (selectedBackend.value === 'gpt') {
    const ready = Boolean(store.config.translation?.openai_api_key);
    return {
      label,
      status: ready ? 'ready' : 'pending',
      detail: ready ? '已填入 OpenAI API Key' : '尚未填入 OpenAI API Key，請前往設定頁填寫或先關閉翻譯。',
    };
  }

  if (selectedBackend.value === 'gemini') {
    const ready = Boolean(store.config.translation?.google_api_key);
    return {
      label,
      status: ready ? 'ready' : 'pending',
      detail: ready ? '已填入 Gemini API Key' : '尚未填入 Gemini API Key，請前往設定頁填寫或先關閉翻譯。',
    };
  }

  return null;
});
const readinessItems = computed(() => [
  sourceCheck.value
    ? { label: '音訊來源', status: sourceCheck.value.status, detail: sourceCheck.value.message }
    : { label: '音訊來源', status: audioSourceChosen.value ? 'ready' : 'unknown', detail: audioSourceChosen.value ? '已選擇音訊來源' : '請先選擇音訊來源' },
  { label: '語音辨識', status: selectedAsrModelDownloaded.value ? 'ready' : (selectedAsrDownloadTask.value?.status === 'failed' ? 'error' : 'unknown'), detail: selectedAsrModelDownloaded.value ? '辨識模型已準備完成' : '請先完成辨識模型設定' },
  ...(translationReadinessItem.value ? [translationReadinessItem.value] : []),
]);
const showReadinessChecklist = computed(() => readinessItems.value.some(item => item.status !== 'ready'));

// 自動保存 debounce timer
const runtimeCapabilities = computed(() => {
  const runtime = store.runtimeStatus;
  if (!runtime) return null;
  if (selectedModelComputeBackend.value === runtime.effective_asr_compute_backend) {
    return runtime.asr_capabilities || runtime.capabilities;
  }
  return selectedModelComputeBackend.value === 'gpu' ? runtime.capabilities : null;
});
const allowedLocalAsrEngines = computed<string[]>(() =>
  runtimeCapabilities.value?.local_asr_engines?.length
    ? runtimeCapabilities.value.local_asr_engines.filter(engine => LOCAL_ASR_ENGINES.includes(engine))
    : LOCAL_ASR_ENGINES
);
const allowedRemoteAsrEngines = computed<readonly string[]>(() =>
  runtimeCapabilities.value?.remote_asr_engines?.length
    ? runtimeCapabilities.value.remote_asr_engines
    : REMOTE_ASR_ENGINES
);
const allowedTranscriptionEngines = computed<string[]>(() => [
  ...allowedLocalAsrEngines.value,
  ...allowedRemoteAsrEngines.value,
]);
const allowedQwen3AsrModels = computed<string[]>(() =>
  runtimeCapabilities.value?.qwen3_asr_model_ids?.length
    ? runtimeCapabilities.value.qwen3_asr_model_ids.filter(model => QWEN_ASR_MODELS.includes(model))
    : qwen3AsrModels.map((model) => model.value)
);
const allowedSenseVoiceModels = computed<string[]>(() =>
  runtimeCapabilities.value?.sensevoice_model_ids?.length
    ? runtimeCapabilities.value.sensevoice_model_ids
    : ['iic/SenseVoiceSmall']
);
const allowedParakeetModels = computed<string[]>(() =>
  runtimeCapabilities.value?.parakeet_model_ids?.length
    ? runtimeCapabilities.value.parakeet_model_ids.filter(model => parakeetModels.some(option => option.value === model))
    : parakeetModels.map((model) => model.value).filter(model => selectedModelComputeBackend.value === 'cpu' || !CPU_ONLY_PARAKEET_MODELS.includes(model))
);

function coerceRuntimeLimitedSelections() {
  if (interfaceMode.isSimple) {
    applySimpleAsr();
    return;
  }
  if (!allowedTranscriptionEngines.value.includes(selectedTranscriptionEngine.value)) {
    selectedTranscriptionEngine.value = allowedTranscriptionEngines.value.includes('qwen3-asr')
      ? 'qwen3-asr'
      : allowedTranscriptionEngines.value[0] || 'openai-api';
  }
  if (!allowedQwen3AsrModels.value.includes(selectedQwen3AsrModel.value)) {
    selectedQwen3AsrModel.value = allowedQwen3AsrModels.value[0] || 'Qwen/Qwen3-ASR-0.6B';
  }
  if (!allowedSenseVoiceModels.value.includes(selectedSenseVoiceModel.value)) {
    selectedSenseVoiceModel.value = allowedSenseVoiceModels.value[0] || 'iic/SenseVoiceSmall';
  }
  if (!allowedParakeetModels.value.includes(selectedParakeetModel.value)) {
    selectedParakeetModel.value = allowedParakeetModels.value[0] || PARAKEET_V3_MODEL_ID;
  }
}

let _homeAutoSaveTimer: ReturnType<typeof setTimeout> | null = null;
let homeSyncSource: EventSource | null = null;
let homePollingTimer: ReturnType<typeof setInterval> | null = null;
let homeSyncInterrupted = false;
const isApplyingExternalConfig = ref(false);
const lastAppliedHomeConfigSnapshot = ref('');

function migratedHomeTranscription(cfg: Config) {
  const saved = cfg.transcription ?? {};
  const cpu = store.runtimeStatus?.profile === 'cpu' || saved.asr_compute_backend === 'cpu'
    || (saved.asr_compute_backend !== 'gpu' && store.runtimeStatus?.effective_asr_compute_backend === 'cpu');
  return migrateAsrSettings(saved, cpu ? 'cpu' : 'gpu', store.runtimeStatus?.capabilities.parakeet_model_ids);
}

function normalizeInputLanguage(language: string | null | undefined): string {
  const normalized = String(language || 'auto').trim().toLowerCase();
  if (!normalized) return 'auto';
  if (normalized === 'zh') return 'zh-tw';
  if (normalized === 'zh-hant' || normalized === 'traditional chinese' || normalized === '繁體中文') return 'zh-tw';
  if (normalized === 'zh-hans' || normalized === 'simplified chinese' || normalized === '簡體中文') return 'zh-cn';
  return normalized;
}

function restoreLiveAudioSource(source: unknown): AudioSource {
  return restoreAudioSource(source === 'file' ? 'system_audio' : source, 'url');
}

function buildHomeConfigSnapshotFromConfig(cfg: Config): string {
  const transcription = migratedHomeTranscription(cfg);
  return JSON.stringify({
    urlInput: cfg.input?.url || '',
    audioSource: restoreLiveAudioSource(cfg.input?.audio_source),
    selectedDeviceIndex: cfg.input?.audio_source === 'microphone' ? null : (cfg.input?.device_index ?? null),
    selectedTranscriptionEngine: getAsrEngine(transcription),
    selectedAsrComputeBackend: transcription.asr_compute_backend || 'auto',
    selectedQwen3AsrModel: (typeof transcription.qwen3_asr_model === 'string' && transcription.qwen3_asr_model) || QWEN_ASR_MODELS[0],
    selectedSenseVoiceModel: (typeof transcription.sensevoice_model === 'string' && transcription.sensevoice_model) || 'iic/SenseVoiceSmall',
    selectedParakeetModel: (typeof transcription.nemo_asr_model === 'string' && transcription.nemo_asr_model) || PARAKEET_V3_MODEL_ID,
    selectedOpenAiTranscriptionModel: (typeof transcription.openai_transcription_model === 'string' && transcription.openai_transcription_model) || 'whisper-1',
    selectedGeminiTranscriptionModel: (typeof transcription.gemini_transcription_model === 'string' && transcription.gemini_transcription_model.trim()) || DEFAULT_GEMINI_ASR_MODEL,
    selectedInputLanguage: normalizeInputLanguage(typeof transcription.language === 'string' ? transcription.language : undefined),
    selectedOutputLanguage: cfg.translation?.target_language || 'Traditional Chinese',
    selectedBackend: cfg.translation?.backend || 'gpt',
    translationEnabled: cfg.translation?.backend !== 'none',
    publicPort: cfg.server?.public_port ?? 8765,
    subtitleSharingEnabled: cfg.server?.enable_subtitle_sharing !== false,
  });
}

function buildHomeConfigSnapshotFromRefs(): string {
  return JSON.stringify({
    urlInput: urlInput.value,
    audioSource: audioSource.value,
    selectedDeviceIndex: selectedDeviceIndex.value,
    selectedTranscriptionEngine: selectedTranscriptionEngine.value,
    selectedAsrComputeBackend: selectedAsrComputeBackend.value,
    selectedQwen3AsrModel: selectedQwen3AsrModel.value,
    selectedSenseVoiceModel: selectedSenseVoiceModel.value,
    selectedParakeetModel: selectedParakeetModel.value,
    selectedOpenAiTranscriptionModel: selectedOpenAiTranscriptionModel.value,
    selectedGeminiTranscriptionModel: selectedGeminiTranscriptionModel.value,
    selectedInputLanguage: selectedInputLanguage.value,
    selectedOutputLanguage: selectedOutputLanguage.value,
    selectedBackend: selectedBackend.value,
    translationEnabled: translationEnabled.value,
    publicPort: publicPort.value,
    subtitleSharingEnabled: subtitleSharingEnabled.value,
  });
}

/** 將 HomeView UI ref 的值逆向映射並批次寫回 config.yaml */
let homeConfigSave: Promise<void> = Promise.resolve();
function saveHomeConfigToBackend(requireSuccess = false) {
  homeConfigSave = homeConfigSave.catch(() => {}).then(() => persistHomeConfigToBackend(requireSuccess));
  return homeConfigSave;
}

async function persistHomeConfigToBackend(requireSuccess = false) {
  try {
    const engine = selectedTranscriptionEngine.value;
    const computeBackendChanged = store.config.transcription?.asr_compute_backend !== selectedAsrComputeBackend.value;
    const transcriptionPatch = {
      ...migratedHomeTranscription(store.config),
      asr_compute_backend: selectedAsrComputeBackend.value,
      qwen3_asr_model: selectedQwen3AsrModel.value,
      sensevoice_model: selectedSenseVoiceModel.value,
      nemo_asr_model: selectedParakeetModel.value,
      openai_transcription_model: selectedOpenAiTranscriptionModel.value,
      gemini_transcription_model: selectedGeminiTranscriptionModel.value,
      nemo_asr_dtype: store.config.transcription?.nemo_asr_dtype || 'bfloat16',
      language: !interfaceMode.isSimple && engine === 'parakeet-ctc-ja'
        ? parakeetLanguageForModel(selectedParakeetModel.value)
        : selectedInputLanguage.value,
      backend: engine,
      use_qwen3_asr: engine === 'qwen3-asr',
      use_sensevoice_asr: engine === 'sensevoice',
      use_nemo_asr: engine === 'parakeet-ctc-ja',
      use_openai_transcription_api: engine === 'openai-api',
      use_gemini_transcription_api: engine === 'gemini-api',
    };
    const inputPatch = {
      ...store.config.input,
      url: urlInput.value,
      audio_source: audioSource.value,
      device_index: selectedDeviceIndex.value,
    };
    const translationPatch = {
      ...store.config.translation,
      backend: translationEnabled.value ? selectedBackend.value : 'none',
      target_language: selectedOutputLanguage.value,
    };
    const updatedConfig = await configApi.updateConfig({
      input: inputPatch,
      transcription: transcriptionPatch,
      translation: translationPatch,
    });
    store.applyConfigSections({
      input: updatedConfig.input,
      transcription: updatedConfig.transcription,
      translation: updatedConfig.translation,
    });
    if (computeBackendChanged) {
      await store.loadRuntimeStatus();
      coerceRuntimeLimitedSelections();
    }
    // 更新本地 store 快照
    lastAppliedHomeConfigSnapshot.value = buildHomeConfigSnapshotFromConfig(store.config);
  } catch (e) {
    console.warn('[HomeView] 自動保存 config 失敗:', e);
    if (requireSuccess) throw e;
  }
}

function debouncedSaveHomeConfig() {
  if (_homeAutoSaveTimer !== null) clearTimeout(_homeAutoSaveTimer);
  _homeAutoSaveTimer = setTimeout(() => {
    _homeAutoSaveTimer = null;
    saveHomeConfigToBackend();
  }, 800);
}

// 配置狀態檢查
interface ConfigWarning {
  level: 'warning' | 'error';
  message: string;
  page?: string;
  actionLabel?: string;
}

const configWarnings = computed<ConfigWarning[]>(() => {
  const warnings: ConfigWarning[] = [];
  const config = store.config;
  if (!config) return warnings;

  const requiresUrlInput = audioSource.value === 'url';
  if (requiresUrlInput && !(urlInput.value || '').trim()) {
    warnings.push({
      level: 'warning',
      message: '未設定 YouTube Live／Twitch／X／TikTok 直播網址',
      page: 'home-input',
      actionLabel: '前往直播網址',
    });
  }

  const requiresDeviceSelection = audioSource.value === 'system_audio';
  if (requiresDeviceSelection && (availableDevices.value || []).length === 0 && isLoadingDevices.value === false) {
    warnings.push({
      level: 'warning',
      message: '設備列表尚未載入，將使用系統預設設備'
    });
  }

  if (selectedTranscriptionEngine.value === 'gemini-api'
      && !config.transcription?.google_api_key?.trim() && !config.translation?.google_api_key?.trim()) {
    warnings.push({
      level: 'error',
      message: 'Gemini 雲端 ASR 需要 Google API 金鑰',
      page: 'transcription'
    });
  }

  if (config.transcription?.use_openai_transcription_api && !config.transcription?.openai_api_key) {
    warnings.push({
      level: 'error',
      message: 'OpenAI ASR API Key 未設定',
      page: 'transcription'
    });
  }

  if (effectiveTranslationEnabled.value && !externalFamilyEndpoint.value && selectedBackend.value === 'gpt' && !config.translation?.openai_api_key) {
    warnings.push({
      level: 'error',
      message: 'OpenAI API Key 未設定',
      page: 'translation'
    });
  }

  if (effectiveTranslationEnabled.value && !externalFamilyEndpoint.value && selectedBackend.value === 'gemini' && !config.translation?.google_api_key) {
    warnings.push({
      level: 'error',
      message: 'Google API Key 未設定',
      page: 'translation'
    });
  }

  return warnings;
});

const hasErrors = computed(() => (configWarnings.value || []).some(w => w.level === 'error'));
const isConfigReady = computed(() => {
  if (hasErrors.value) return false;

  if (audioSource.value === 'url') {
    return !!(urlInput.value || '').trim();
  }

  if (audioSource.value === 'system_audio') {
    return true; // null = 使用系統預設設備，視為有效
  }

  if (audioSource.value === 'process_audio') return processAudioSupported.value && !!selectedProcessTarget.value && !isLoadingProcessTargets.value;

  return false;
});

// 日誌
const logs = ref<string[]>([]);
const logContainer = ref<HTMLElement | null>(null);

function addLog(message: string) {
  const timestamp = new Date().toLocaleTimeString();
  logs.value.push(`[${timestamp}] ${message}`);
  // 自動捲動到底部
  if (logContainer.value) {
    setTimeout(() => {
      if (logContainer.value) {
        logContainer.value.scrollTop = logContainer.value.scrollHeight;
      }
    }, 10);
  }
}

// 載入設備列表
async function loadDevices() {
  if (audioSource.value !== 'system_audio') {
    return;
  }

  isLoadingDevices.value = true;
  try {
    const result = await translationApi.getDevices();
    if (audioSource.value === 'system_audio') {
      availableDevices.value = result.devices.system_audio;
    }
    addLog(`已載入 ${availableDevices.value.length} 個設備`);
    // 自動選取預設設備，如果目前未選擇
    if (selectedDeviceIndex.value === null && !isApplyingExternalConfig.value) {
      const defaultDevice = availableDevices.value.find((d) => d.is_default);
      if (defaultDevice) {
        selectedDeviceIndex.value = defaultDevice.index;
        addLog(`已自動選取預設設備: ${defaultDevice.name}`);
      }
    }
  } catch (error: any) {
    addLog(`❌ 載入設備失敗: ${error.message}`);
  } finally {
    isLoadingDevices.value = false;
  }
}

// 當音訊來源改變時
async function onAudioSourceChange() {
  sourceCheck.value = null;
  selectedDeviceIndex.value = null;
  availableDevices.value = [];
  selectedProcessTargetKey.value = null;
  if (audioSource.value === 'process_audio') await loadProcessAudioTargets();

  if (audioSource.value === 'system_audio') {
    await loadDevices();
  }
}

/** 將後端 config 對應至 HomeView 各 ref（僅首次載入時呼叫） */
async function applyConfigToRefs(cfg: Config) {
  isApplyingExternalConfig.value = true;
  try {
    urlInput.value = cfg.input?.url || '';
    audioSource.value = restoreLiveAudioSource(cfg.input?.audio_source);
    selectedProcessTargetKey.value = null;
    if (audioSource.value === 'process_audio') await loadProcessAudioTargets();
    selectedDeviceIndex.value = cfg.input?.audio_source === 'microphone' ? null : (cfg.input?.device_index ?? null);
    const transcription = migratedHomeTranscription(cfg);
    selectedAsrComputeBackend.value = typeof transcription.asr_compute_backend === 'string'
      ? transcription.asr_compute_backend : 'auto';
    selectedQwen3AsrModel.value = (typeof transcription.qwen3_asr_model === 'string' && transcription.qwen3_asr_model) || QWEN_ASR_MODELS[0];
    selectedSenseVoiceModel.value = (typeof transcription.sensevoice_model === 'string' && transcription.sensevoice_model) || 'iic/SenseVoiceSmall';
    selectedParakeetModel.value = (typeof transcription.nemo_asr_model === 'string' && transcription.nemo_asr_model) || PARAKEET_V3_MODEL_ID;
    selectedOpenAiTranscriptionModel.value = (typeof transcription.openai_transcription_model === 'string' && transcription.openai_transcription_model) || 'whisper-1';
    selectedGeminiTranscriptionModel.value = (typeof transcription.gemini_transcription_model === 'string' && transcription.gemini_transcription_model.trim()) || DEFAULT_GEMINI_ASR_MODEL;
    selectedTranscriptionEngine.value = getAsrEngine(transcription);
    selectedInputLanguage.value = normalizeInputLanguage(typeof transcription.language === 'string' ? transcription.language : undefined);
    coerceRuntimeLimitedSelections();
    selectedOutputLanguage.value = cfg.translation?.target_language || 'Traditional Chinese';
    selectedBackend.value = cfg.translation?.backend || 'gpt';
    translationEnabled.value = cfg.translation?.backend !== 'none';
    subtitleSharingEnabled.value = cfg.server?.enable_subtitle_sharing !== false;
    publicPort.value = cfg.server?.public_port ?? publicPort.value;

    if (audioSource.value === 'system_audio') {
      await loadDevices();
    } else {
      availableDevices.value = [];
    }

    lastAppliedHomeConfigSnapshot.value = buildHomeConfigSnapshotFromConfig(cfg);
  } finally {
    nextTick(() => {
      isApplyingExternalConfig.value = false;
    });
  }
}

async function syncHomeStateFromBackend(force = false, syncLlama = false) {
  if (!force && _homeAutoSaveTimer !== null) {
    return;
  }

  await store.loadConfig();
  if (force || !store.runtimeStatus) {
    try {
      await store.loadRuntimeStatus();
    } catch (error) {
      console.warn('[HomeView] runtime status refresh failed:', error);
    }
  }
  const incomingSnapshot = buildHomeConfigSnapshotFromConfig(store.config);

  const shouldApplyConfig = force || (
    incomingSnapshot !== lastAppliedHomeConfigSnapshot.value &&
    buildHomeConfigSnapshotFromRefs() === lastAppliedHomeConfigSnapshot.value
  );
  if (shouldApplyConfig) {
    await applyConfigToRefs(store.config);
  }

  if (selectedModelNeedsJaPunctuation.value && !jaPunctStatus.value?.installed) {
    void refreshJaPunctStatus();
  }

  if (shouldApplyConfig && syncLlama) {
    try {
      await llamaStore.loadConfig();
      await llamaStore.refreshServerStatus();
    } catch (error) {
      console.warn('[HomeView] 同步 Llama 狀態失敗:', error);
    }
  }
}

useAppSyncEvents({
  onConfigUpdated: async (payload) => {
    if (payload.config) store.applyConfigSnapshot(payload.config);
    else await store.loadConfig(true);
    await syncHomeStateFromBackend(true, payload.section === '*' || payload.section === 'llama');
  },
  onConfigReset: async (payload) => {
    if (payload.config) store.applyConfigSnapshot(payload.config);
    else await store.loadConfig(true);
    await syncHomeStateFromBackend(true, true);
  },
  onConfigImported: async (payload) => {
    if (payload.config) store.applyConfigSnapshot(payload.config);
    else await store.loadConfig(true);
    await syncHomeStateFromBackend(true, true);
  },
  onTranslationStarted: async () => {
    await store.syncRunningState();
  },
  onTranslationStopped: async () => {
    store.clearStatus();
    await store.syncRunningState();
  }
});

// 監聽並將後端狀態及錯誤日誌輸出至介面日誌面板
watch(() => store.statusMessage, (newVal) => {
  if (newVal && newVal !== '已複製分享連結' && !newVal.startsWith('字幕分享已')) {
    addLog(`ℹ️ ${newVal}`);
  }
});

watch(() => store.errorMessage, (newVal) => {
  if (newVal) {
    addLog(`❌ ${newVal}`);
  }
});

// Turning translation back on returns to the service used before 僅轉錄, not always OpenAI.
let lastTranslationBackend = '';
watch(translationEnabled, (newVal) => {
  if (newVal && selectedBackend.value === 'none') {
    let rememberedCloud = '';
    try { rememberedCloud = localStorage.getItem('fw.simple.lastCloudBackend') || ''; } catch { /* Storage unavailable. */ }
    selectedBackend.value = lastTranslationBackend || rememberedCloud || 'gpt';
  }
});

watch(selectedBackend, (newVal) => {
  if (newVal !== 'none') lastTranslationBackend = newVal;
  if (newVal === 'none') {
    translationEnabled.value = false;
  } else {
    translationEnabled.value = true;
  }
});

watch(runtimeCapabilities, () => {
  coerceRuntimeLimitedSelections();
});

const simpleCpuBenchmarkPending = ref(false);
const simpleCpuBenchmark = ref<CpuAsrBenchmarkResult | null>(null);
const simpleUsesCohere = computed(() => interfaceMode.isSimple
  && selectedAsrComputeBackend.value === 'cpu'
  && simpleAsrModel(selectedInputLanguage.value) === COHERE_2B_MODEL_ID);
const simpleCpuBenchmarkChecking = computed(() => simpleUsesCohere.value && simpleCpuBenchmarkPending.value);
const simpleNanoRecommendation = computed(() => {
  const result = simpleCpuBenchmark.value;
  return simpleUsesCohere.value && !store.isRunning && !isLoading.value && !isPreparingAsrModel.value && !interfaceMode.cohereChoice
    && result?.available && result.recommended_model === COHERE_NANO_MODEL_ID ? result.explanation : '';
});

watch([simpleUsesCohere, () => store.isRunning], async ([usesCohere, running]) => {
  if (!usesCohere || running || interfaceMode.cohereChoice) return;
  simpleCpuBenchmarkPending.value = true;
  try {
    simpleCpuBenchmark.value = await runtimeApi.benchmarkCpuAsr();
  } catch {
    // The default model remains usable if the speed check fails.
  } finally {
    simpleCpuBenchmarkPending.value = false;
  }
});

function rememberSimpleCohereChoice(choice: 'nano' | '2b') {
  if (!simpleNanoRecommendation.value) return;
  interfaceMode.rememberCohereChoice(choice === 'nano' ? COHERE_NANO_MODEL_ID : COHERE_2B_MODEL_ID);
  applySimpleAsr();
}

function applySimpleAsr() {
  if (!interfaceMode.isSimple || store.isRunning) return;
  selectedAsrComputeBackend.value = 'cpu';
  const model = simpleAsrModel(selectedInputLanguage.value);
  if (model === 'iic/SenseVoiceSmall') {
    selectedTranscriptionEngine.value = 'sensevoice';
    selectedSenseVoiceModel.value = model;
  } else {
    selectedTranscriptionEngine.value = 'parakeet-ctc-ja';
    selectedParakeetModel.value = (model === COHERE_2B_MODEL_ID ? interfaceMode.cohereChoice ?? model : model)
      ?? PARAKEET_V3_MODEL_ID;
  }
}

watch([() => interfaceMode.isSimple, selectedInputLanguage, () => store.isRunning], applySimpleAsr);

watch(
  [selectedAsrModelId, selectedInputLanguage, () => runtimeCapabilities.value?.asr_model_capabilities],
  () => {
    if (interfaceMode.isSimple) return;
    const coerced = coerceLanguageForModel(
      runtimeCapabilities.value?.asr_model_capabilities,
      selectedAsrModelId.value,
      selectedInputLanguage.value,
    );
    if (coerced !== selectedInputLanguage.value) {
      selectedInputLanguage.value = coerced;
    }
  },
  { immediate: true, flush: 'post' },
);

function stopHomePolling() {
  if (homePollingTimer !== null) {
    clearInterval(homePollingTimer);
    homePollingTimer = null;
  }
}

function refreshHomeState() {
  void syncHomeStateFromBackend();
  void store.syncRunningState();
}

function updateHomePolling() {
  if (document.hidden) {
    stopHomePolling();
  } else if (homePollingTimer === null) {
    homePollingTimer = setInterval(() => {
      if (document.hidden) return;
      void store.syncRunningState();
      if (homeSyncSource?.readyState !== EventSource.OPEN) {
        void syncHomeStateFromBackend();
      }
    }, 10_000);
  }
}

function handleHomeSyncError(event: Event) {
  if ('data' in event) return;
  homeSyncInterrupted = true;
}

function handleHomeSyncOpen() {
  if (homeSyncInterrupted) refreshHomeState();
  homeSyncInterrupted = false;
}

function handleHomeVisibilityChange() {
  if (!document.hidden) refreshHomeState();
  updateHomePolling();
}

onMounted(() => {
  homeSyncSource = acquireSyncEventSource();
  homeSyncInterrupted = homeSyncSource.readyState !== EventSource.OPEN;
  homeSyncSource.addEventListener('open', handleHomeSyncOpen);
  homeSyncSource.addEventListener('error', handleHomeSyncError);
  document.addEventListener('visibilitychange', handleHomeVisibilityChange);
  updateHomePolling();
});

onMounted(async () => {
  // Check once per application/browser session. Never download or apply here.
  void checkAppUpdateOnceAfterStartup();
  // 載入公開端口資訊
  await fetchPublicPort();
  await checkSystemDependencies();
  await modelDownloadStore.refreshAll();
  // Llama 初始化在背景執行，不阻塞頁面顯示
  llamaStore.initialize().catch((e: any) => {
    console.warn('[HomeView] llamaStore 初始化失敗:', e);
  });

  if (!store.isConfigInitialized) {
    // 首次開啟：從後端載入配置並套用
    await syncHomeStateFromBackend(true, true);
    store.isConfigInitialized = true;
    addLog('應用程式已初始化');
  } else {
    await syncHomeStateFromBackend(true, true);
    addLog('已同步最新設定');
  }

  await store.syncRunningState();
  applySimpleAsr();
  (window as WindowWithPyQt).pyqt?.updateNativeRecordingState?.(store.isRunning && store.asrReady);

  // 初始化完成後，延後建立 watch 避免初始化誤觸發自動保存
  await nextTick();
  watch(
    [
      urlInput,
      audioSource,
      selectedDeviceIndex,
      selectedAsrComputeBackend,
      selectedTranscriptionEngine,
      selectedQwen3AsrModel,
      selectedSenseVoiceModel,
      selectedParakeetModel,
      selectedOpenAiTranscriptionModel,
      selectedGeminiTranscriptionModel,
      selectedInputLanguage,
      selectedOutputLanguage,
      selectedBackend,
      translationEnabled,
    ],
    (values, previous) => {
      if (isApplyingExternalConfig.value) return;
      // Only the typed URL needs debouncing; a switch or selection is saved at once so
      // it survives a reload or closing the window right after the change.
      const onlyUrlChanged = values.every((value, index) => index === 0 || value === previous[index]);
      if (onlyUrlChanged) {
        debouncedSaveHomeConfig();
        return;
      }
      if (_homeAutoSaveTimer !== null) {
        clearTimeout(_homeAutoSaveTimer);
        _homeAutoSaveTimer = null;
      }
      void saveHomeConfigToBackend();
    },
    { flush: 'post' }
  );

});

onBeforeUnmount(() => {
  // 清除未完成的 debounce timer
  if (_homeAutoSaveTimer !== null) {
    clearTimeout(_homeAutoSaveTimer);
    _homeAutoSaveTimer = null;
    void saveHomeConfigToBackend();
  }
  document.removeEventListener('visibilitychange', handleHomeVisibilityChange);
  stopHomePolling();
  if (homeSyncSource) {
    homeSyncSource.removeEventListener('open', handleHomeSyncOpen);
    homeSyncSource.removeEventListener('error', handleHomeSyncError);
    releaseSyncEventSource();
    homeSyncSource = null;
  }
  // 離開首頁前儲存目前輸入狀態，以便返回時還原
  store.saveHomeInput({
    urlInput: urlInput.value,
    audioSource: audioSource.value,
    selectedDeviceIndex: selectedDeviceIndex.value,
    selectedTranscriptionEngine: selectedTranscriptionEngine.value,
    selectedQwen3AsrModel: selectedQwen3AsrModel.value,
    selectedInputLanguage: selectedInputLanguage.value,
    selectedOutputLanguage: selectedOutputLanguage.value,
    selectedBackend: selectedBackend.value,
    translationEnabled: translationEnabled.value
  });
});

const adoptedWarning = ref('');
async function handleStart() {
  if (store.isRunning || isLoading.value) return;
  adoptedWarning.value = '';
  if (audioSource.value === 'process_audio') {
    await loadProcessAudioTargets();
    if (!processAudioSupported.value || !selectedProcessTarget.value) {
      store.errorMessage = !processAudioSupported.value ? processAudioMessage.value : '請從目前視窗清單重新選擇應用程式。';
      return;
    }
  }
  if (interfaceMode.isSimple) {
    if (!simpleAsrModel(selectedInputLanguage.value)) {
      store.errorMessage = '請選擇簡單模式支援的輸入語言；未列出的語言請使用進階模式。';
      return;
    }
    applySimpleAsr();
    try {
      await saveHomeConfigToBackend(true);
    } catch {
      store.errorMessage = 'CPU ASR 設定儲存失敗，請重試。';
      return;
    }
  }
  // 驗證輸入
  if (audioSource.value === 'url') {
    if (!urlInput.value.trim()) {
      store.errorMessage = '請輸入 YouTube Live、Twitch、X、TikTok 等直播網址';
      return;
    }
  }

  if (hasErrors.value) {
    store.errorMessage = '請先修正配置錯誤';
    return;
  }

  // Simple mode: finish the speed check before offering the 2B download, so a weak PC is not
  // asked to download 2B only to be told afterwards that Nano suits it better.
  if (simpleUsesCohere.value && !interfaceMode.cohereChoice && !selectedAsrModelDownloaded.value) {
    try {
      const result = await runtimeApi.benchmarkCpuAsr();
      simpleCpuBenchmark.value = result;
      if (result.available && result.recommended_model === COHERE_NANO_MODEL_ID) {
        store.errorMessage = '這台電腦建議改用 Cohere Nano，請先在上方選擇要使用的模型再開始';
        return;
      }
    } catch {
      // The check is advisory; continue with Cohere 2B.
    }
  }

  if (selectedDownloadEngine.value && !selectedAsrModelDownloaded.value) {
    const confirmed = window.confirm(
      `尚未下載 ASR 模型「${selectedAsrModelId.value}」。\n\n要現在下載嗎？下載完成後會自動繼續啟動即時轉譯。`
    );
    if (!confirmed) {
      store.errorMessage = '需要先下載所選的 ASR 模型才能開始轉譯';
      return;
    }
    try {
      isPreparingAsrModel.value = true;
      addLog(`⬇️ 開始下載 ASR 模型：${selectedAsrModelId.value}`);
      await modelDownloadStore.ensureDownloaded(
        selectedDownloadEngine.value,
        selectedAsrModelId.value,
        selectedModelComputeBackend.value,
      );
      addLog(`✅ ASR 模型下載完成：${selectedAsrModelId.value}`);
    } catch (error: any) {
      const message = error.response?.data?.detail || error.message || '模型下載失敗';
      store.errorMessage = message;
      addLog(`❌ ASR 模型下載失敗：${message}`);
      return;
    } finally {
      isPreparingAsrModel.value = false;
    }
  }
  isLoading.value = true;
  addLog('啟動翻譯系統...');
  addLog(`音訊來源: ${audioSource.value}`);
  if (audioSource.value === 'url') {
    addLog(`URL: ${urlInput.value}`);
  } else if (audioSource.value === 'process_audio') {
    addLog(`目標: ${selectedProcessTarget.value?.process_name} — ${selectedProcessTarget.value?.title}`);
  } else {
    addLog(`設備: ${selectedDeviceIndex.value === null ? '自動選擇' : selectedDeviceIndex.value}`);
  }
  addLog(`轉錄引擎: ${selectedTranscriptionEngine.value}`);
  addLog(`模型: ${selectedAsrModelId.value}`);
  addLog(`輸入語言: ${selectedInputLanguage.value}`);
  addLog(`翻譯後端: ${selectedBackend.value}`);
  addLog(`目標語言: ${selectedOutputLanguage.value}`);

  try {
    if (effectiveTranslationEnabled.value && ['llama', 'localllm'].includes(selectedBackend.value) && !externalFamilyEndpoint.value) {
      // A compatible server may have started after launch on the configured port; adopt it first.
      try { await llamaApi.probeServer(); } catch { /* fall back to the cached status */ }
      await llamaStore.refreshServerStatus();
      if (llamaStore.isServerRunning && !llamaStore.isServerReady) {
        addLog('正在等待本機翻譯模型就緒…');
        // Match the store's startup polling limit and interval.
        const maxRetries = 60;
        for (let retries = 0; retries < maxRetries; retries++) {
          await llamaStore.refreshServerStatus();
          if (llamaStore.isServerReady) break;
          if (!llamaStore.isServerRunning) {
            throw new Error(llamaStore.serverStatus.last_error || 'llama.cpp 啟動後立即結束');
          }
          await new Promise(resolve => setTimeout(resolve, 1000));
        }
        if (!llamaStore.isServerReady) {
          throw new Error('伺服器啟動超時，請檢查日誌');
        }
        addLog('本機翻譯模型已就緒');
      } else if (!llamaStore.isServerReady) {
        if (!llamaStore.selectedModelPath) {
          store.errorMessage = '尚未選擇本機翻譯模型，請先到「本地翻譯」頁選擇或下載。';
          return;
        }
        addLog('正在啟動本機翻譯模型…');
        await llamaStore.setLocalLlmEnabled(true);
        addLog('本機翻譯模型已就緒');
      }
    }
    const adopted = llamaStore.serverStatus;
    if (effectiveTranslationEnabled.value && ['llama', 'localllm'].includes(selectedBackend.value)
      && !externalFamilyEndpoint.value && llamaStore.isServerReady && adopted.gpu_selection?.mode === 'external') {
      const url = adopted.server_url || '';
      // The probe reports 未知模型 when the server does not name its model.
      const reported = adopted.current_model || '';
      const current = reported === '未知模型' ? '' : reported;
      addLog(`使用連接埠上已在執行的翻譯服務：${url}（${reported || '未知模型'}）`);
      const selected = llamaStore.selectedModelPath.split(/[\\/]/).pop() || '';
      const selectedStem = selected.replace(/\.gguf$/i, '').toLowerCase();
      const currentStem = current.replace(/\.gguf$/i, '').toLowerCase();
      if (!current.trim()) {
        addLog('無法確認執行中的模型名稱');
        if (selected) {
          adoptedWarning.value = `⚠️ 使用連接埠上已在執行的翻譯服務：${url}，無法確認是否為所選的 ${selected}。`;
          addLog(adoptedWarning.value);
        }
      }
      if (selectedStem && current.trim() && !currentStem.includes(selectedStem) && !selectedStem.includes(currentStem)) {
        adoptedWarning.value = `⚠️ 使用連接埠上已在執行的翻譯服務：${url}（${current}），不是所選的 ${selected}。`;
        addLog(adoptedWarning.value);
      }
    }
    // 使用新的 API 格式
    if (_homeAutoSaveTimer !== null) {
      clearTimeout(_homeAutoSaveTimer);
      _homeAutoSaveTimer = null;
    }
    await saveHomeConfigToBackend(true);
    const result = await translationApi.start({
      audio_source: audioSource.value,
      ...(audioSource.value === 'process_audio' && selectedProcessTarget.value ? {
        process_id: selectedProcessTarget.value.process_id,
        process_start_time: selectedProcessTarget.value.process_start_time,
        window_handle: selectedProcessTarget.value.window_handle,
        process_name: selectedProcessTarget.value.process_name,
        title: selectedProcessTarget.value.title,
      } : {}),
      url: audioSource.value === 'url' ? urlInput.value : undefined,
      device_index: audioSource.value === 'system_audio'
        ? (selectedDeviceIndex.value ?? undefined)
        : undefined,
      model: selectedAsrModelId.value,
      transcription_engine: selectedTranscriptionEngine.value,
      qwen3_asr_model: selectedTranscriptionEngine.value === 'qwen3-asr'
        ? selectedQwen3AsrModel.value : undefined,
      sensevoice_model: selectedTranscriptionEngine.value === 'sensevoice'
        ? selectedSenseVoiceModel.value : undefined,
      nemo_asr_model: selectedTranscriptionEngine.value === 'parakeet-ctc-ja'
        ? selectedParakeetModel.value : undefined,
      nemo_asr_dtype: selectedTranscriptionEngine.value === 'parakeet-ctc-ja'
        ? (store.config.transcription?.nemo_asr_dtype || 'bfloat16') : undefined,
      qwen3_flash_attention: selectedTranscriptionEngine.value === 'qwen3-asr'
        ? store.config.transcription?.qwen3_flash_attention : undefined,
      qwen3_dtype: selectedTranscriptionEngine.value === 'qwen3-asr'
        ? store.config.transcription?.qwen3_dtype : undefined,
      input_language: !interfaceMode.isSimple && selectedTranscriptionEngine.value === 'parakeet-ctc-ja'
        ? parakeetLanguageForModel(selectedParakeetModel.value)
        : selectedInputLanguage.value,
      target_language: translationEnabled.value ? selectedOutputLanguage.value : undefined,
      gpt_model: translationEnabled.value ? store.config.translation?.gpt_model : undefined,
      translation_backend: translationEnabled.value ? selectedBackend.value : undefined,
      translation_enabled: effectiveTranslationEnabled.value
    }, true);

    // 更新 store 狀態
    await store.markSessionStarted();
    store.isRunning = true;
    store.asrReady = false;
    store.currentTaskId = result.task_id;
    if (audioSource.value === 'url') {
      store.currentUrl = urlInput.value;
    } else {
      store.currentUrl = audioSource.value === 'process_audio' ? `${selectedProcessTarget.value?.process_name} — ${selectedProcessTarget.value?.title}` : `${audioSource.value}${selectedDeviceIndex.value !== null ? ` (設備 ${selectedDeviceIndex.value})` : ''}`;
    }

    // 清空字幕歷史
    store.subtitles = [];

    // 🔧 重要: 連接 SSE 以接收字幕事件
    store.connectEventSource(result.task_id);

    addLog('✅ 翻譯系統已啟動');
    addLog(`Task ID: ${result.task_id}`);
    addLog('📡 SSE 連接已建立');
    await store.syncRunningState();
  } catch (error: any) {
    const message = error.response?.data?.detail || error.message || '啟動失敗';
    addLog(`❌ 啟動失敗: ${message}`);
    store.errorMessage = message;
  } finally {
    isLoading.value = false;
  }
}

async function handleStop() {
  adoptedWarning.value = '';
  isLoading.value = true;
  addLog('停止翻譯系統...');

  try {
    if (!(await store.stopTranslation())) {
      addLog(`❌ ${store.errorMessage}`);
      return;
    }
    addLog('✅ 翻譯系統已停止');
    await store.syncRunningState();
  } catch (error: any) {
    addLog(`❌ 停止失敗: ${error.message}`);
  } finally {
    isLoading.value = false;
  }
}

function openSubtitleWindow() {
  // 通知主進程開啟字幕視窗
  if ((window as any).pyqt) {
    (window as any).pyqt.openSubtitleWindow();
  } else {
    // 在瀏覽器中開啟新分頁
    window.open('/subtitle', '_blank', 'width=800,height=300');
  }
}

function goToWarningPage(page?: string) {
  if (!page) return;
  if (page === 'home-input') {
    nextTick(() => {
      urlInputRef.value?.scrollIntoView({ behavior: 'smooth', block: 'center' });
      urlInputRef.value?.focus();
    });
    return;
  }
  router.push(`/settings?tab=${page}`);
}

provideHomeContext({
  router, store, configWarnings, hasErrors, availableAppUpdate,
  appUpdateNoticeDismissed, openAppUpdateSettings, ffmpegWarningDismissed, interfaceMode, readinessItems,
  goToWarningPage, urlInput, urlInputRef, localFileInputRef, isLoading,
  isPreparingAsrModel, audioSource, availableDevices, selectedDeviceIndex, isLoadingDevices,
  sourceCheck, isCheckingSource, sourceControlsLocked, processAudioTargets, selectedProcessTargetKey,
  processAudioSupported, processAudioMessage, isLoadingProcessTargets, processTargetKey, selectedProcessTarget,
  loadProcessAudioTargets, addLog, loadDevices, onAudioSourceChange,
  qwen3AsrModels, parakeetModels, selectedAsrModelId, selectedAsrCapability,
  selectedTranscriptionEngine, selectedAsrComputeBackend, selectedQwen3AsrModel, selectedSenseVoiceModel,
  selectedParakeetModel, selectedOpenAiTranscriptionModel, selectedGeminiTranscriptionModel, selectedInputLanguage, selectedOutputLanguage,
  selectedBackend, translationEnabled, sameLanguageSelected, runtimeCapabilities, allowedTranscriptionEngines,
  simpleCpuBenchmarkChecking, simpleNanoRecommendation, rememberSimpleCohereChoice,
  allowedQwen3AsrModels, allowedParakeetModels, modelDownloadStore, selectedDownloadEngine,
  selectedModelComputeBackend, selectedAsrDownloadTask, selectedAsrModelDownloaded, isConfigReady, handleStart,
  handleStop, openSubtitleWindow, llamaStore, externalFamilyEndpoint, logs,
  logContainer, publicPort, publicServerRunning, publicServerError, lanAddresses, selectedLanHost, isLoopbackHost,
  activeCopyPath, subtitleSharingEnabled, subtitleSharingStatusKnown,
  isUpdatingSubtitleSharing, getPublicBase, copyLink, toggleSubtitleSharing,
});
</script>

<template>
  <div class="fw-page commercial-page commercial-home mx-auto flex min-h-full max-w-7xl flex-col justify-between p-3 sm:p-5">
    <div>
      <!-- Header Status Bar -->
      <HomeHeaderStatus />

      <!-- System notification blocks -->
      <HomeUpdateNotice v-if="availableAppUpdate && !appUpdateNoticeDismissed" />

      <HomeFfmpegNotice v-if="showFfmpegWarning" />

      <HomeReadinessNotice v-if="showReadinessChecklist" />

      <!-- 配置警告面板 (僅在有警告/錯誤時動態顯示) -->
      <HomeConfigWarnings v-if="configWarnings.length > 0" />

      <!-- Error/Status Messages -->
      <HomeErrorNotice v-if="store.errorMessage" />

      <HomeStatusNotice v-if="adoptedWarning" :message="adoptedWarning" @dismiss="adoptedWarning = ''" />
      <HomeStatusNotice v-if="store.statusMessage" />
      <HomeStatusNotice v-if="store.asrSlowNotice" :message="store.asrSlowNotice" @dismiss="store.asrSlowNotice = ''" />

      <!-- Dashboard Grid Layout -->
      <div class="grid grid-cols-1 items-start gap-6 lg:grid-cols-12 lg:items-stretch">

        <!-- Left Column: Controls & Configuration (col-span-7 or 8) -->
        <div class="lg:col-span-7 xl:col-span-8 space-y-6">

          <!-- Main Control Card -->
          <div class="fw-panel rounded-2xl border border-white/10 bg-slate-950/90 p-4 shadow-sm sm:p-5">

            <HomeAudioSource />

            <HomeSessionPresets />

            <HomeLanguageSettings />

            <HomeModelDownload v-if="selectedDownloadEngine && (!selectedAsrModelDownloaded || (selectedAsrDownloadTask && ['pending', 'downloading', 'failed'].includes(selectedAsrDownloadTask.status)))" />

            <aside v-if="showJaPunctReminder" class="my-3 min-w-0 rounded-xl border border-sky-400/20 bg-sky-400/5 p-3 text-sm text-slate-200">
              <p>目前選用的日文模型本身不輸出標點，建議下載約 42 MB 的日文標點補強模型以提升斷句與翻譯品質。</p>
              <p v-if="jaPunctMessage" role="status" class="mt-2 break-words [overflow-wrap:anywhere]"
                :class="jaPunctBusy || jaPunctRequestPending ? 'text-sky-200' : 'text-rose-200'">
                {{ jaPunctMessage }}
              </p>
              <div class="mt-2 flex flex-wrap gap-2">
                <button type="button" class="rounded-lg bg-sky-400/15 px-3 py-1.5 font-medium text-sky-100 hover:bg-sky-400/25 disabled:opacity-50"
                  :disabled="jaPunctBusy || jaPunctRequestPending" @click="installJaPunctAddon">
                  立即下載（42 MB）
                </button>
                <button v-if="!jaPunctBusy && !jaPunctRequestPending" type="button"
                  class="rounded-lg px-3 py-1.5 text-slate-300 hover:bg-white/10" @click="dismissJaPunctReminder">
                  暫不提醒
                </button>
              </div>
            </aside>

            <HomeDesktopActions />

          </div>

          <HomeLocalLlm v-if="!interfaceMode.isSimple || selectedBackend === 'llama' || selectedBackend === 'localllm'" />

        </div>

        <!-- Right Column: Monitoring & Sharing (col-span-5 or 4) -->
        <div class="home-monitoring flex min-w-0 flex-col gap-6 lg:col-span-5 xl:col-span-4">

          <HomeSubtitleWindow />

          <HomeLogs v-if="!interfaceMode.isSimple" />

          <HomeSharing v-if="!interfaceMode.isSimple" />

        </div>

      </div>
    </div>

    <!-- Reserve real scroll space so the fixed mobile action bar never hides the final card. -->
    <div class="mobile-action-spacer flex-shrink-0 md:hidden" aria-hidden="true"></div>

    <HomeMobileActions />
  </div>
</template>

<style scoped src="../components/home/home-shared.css"></style>
