<script lang="ts">
import { reactive } from 'vue';

const conversion = reactive({
  isStopping: false,
  taskId: '',
  phase: 'idle' as 'idle' | 'starting' | 'running' | 'completed' | 'stopped' | 'error',
  count: 0,
  outputPath: '',
  message: '',
  preview: [] as Array<{ original: string; translated: string }>,
});
</script>

<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue';
import { useNativePicker } from '../composables/useNativePicker';
import { readinessApi, translationApi, type Config } from '../services/api';
import { asrModelLabel } from '../utils/asrModelLabels';
import { HAAS_MODEL_ID, findAsrCapability, languageOptionsForModel } from '../utils/asrCapabilities';
import { useTranslationStore } from '../stores/translation';

const store = useTranslationStore();
const picker = useNativePicker();
const mediaExtensions = ['mp4', 'mkv', 'webm', 'avi', 'mov', 'mp3', 'wav', 'm4a', 'flac', 'ogg', 'aac', 'wma'];
const browserPicker = ref<HTMLInputElement | null>(null);
const pathInput = ref<HTMLInputElement | null>(null);
const filePath = ref('');
const outputPath = ref('');
const bilingual = ref(false);
const config = ref<Config | null>(null);
const checking = ref(false);
const picking = ref(false);
const inputError = ref('');
const sourceCheck = ref<{ status: 'ready' | 'error' | 'unknown'; message: string; recovery?: string } | null>(null);

const fieldClass = 'w-full min-w-0 rounded-xl border border-white/15 bg-slate-950/40 px-3 py-2.5 text-sm text-white placeholder:text-white/40 focus:border-blue-400 focus:outline-none disabled:opacity-60';
const buttonClass = 'inline-flex items-center justify-center rounded-xl border border-white/15 bg-white/5 px-4 py-2.5 text-sm font-semibold text-white hover:bg-white/10 disabled:cursor-not-allowed disabled:opacity-50';
const panelClass = 'fw-panel min-w-0 space-y-4 rounded-2xl border border-white/10 bg-white/5 p-4 sm:p-6';
const otherTaskRunning = computed(() => store.isRunning && store.currentTaskId !== conversion.taskId);
const fileTaskRunning = computed(() => store.isRunning && !!conversion.taskId && store.currentTaskId === conversion.taskId);
const fieldsLocked = computed(() => conversion.phase === 'starting' || fileTaskRunning.value || conversion.isStopping);
const preview = computed(() => conversion.phase === 'running' ? store.subtitles.slice(-12) : conversion.preview);

const asrEngines = {
  'faster-whisper': { label: 'Faster Whisper', key: 'model', flags: 'use_faster_whisper', models: ['base', 'tiny', 'small', 'medium', 'large-v2', 'large-v3', 'large-v3-turbo'] },
  'qwen3-asr': { label: 'Qwen3-ASR', key: 'qwen3_asr_model', flags: 'use_qwen3_asr', models: ['Qwen/Qwen3-ASR-1.7B', 'Qwen/Qwen3-ASR-0.6B', 'jaykwok/Qwen3-ASR-1.7B-JA-Anime-Galgame'] },
  sensevoice: { label: 'SenseVoice', key: 'sensevoice_model', flags: 'use_sensevoice_asr', models: ['iic/SenseVoiceSmall'] },
  'fun-asr-nano': { label: 'Fun-ASR Nano', key: 'fun_asr_model', flags: 'use_fun_asr', models: ['FunAudioLLM/Fun-ASR-Nano-2512', 'FunAudioLLM/Fun-ASR-MLT-Nano-2512'] },
  'parakeet-ctc-ja': { label: 'Parakeet／NeMo', key: 'nemo_asr_model', flags: 'use_nemo_asr', models: ['nvidia/parakeet-tdt_ctc-0.6b-ja', HAAS_MODEL_ID, 'nvidia/parakeet-tdt-0.6b-v3', 'nvidia/parakeet-tdt_ctc-1.1b', 'grider-transwithai/parakeet-ctc-1.1b-ja'] },
  'openai-api': { label: 'OpenAI API', key: 'openai_transcription_model', flags: 'use_openai_transcription_api', models: ['whisper-1', 'gpt-4o-transcribe', 'gpt-4o-mini-transcribe'] },
} as const;
type AsrEngine = keyof typeof asrEngines;
const engineIds = Object.keys(asrEngines) as AsrEngine[];
const engine = ref<AsrEngine>('faster-whisper');
const models = reactive<Partial<Record<AsrEngine, string>>>({});
const asrModel = computed({
  get: () => models[engine.value] || '',
  set: (value: string) => { models[engine.value] = value; },
});
const computeBackend = ref<'cpu' | 'gpu'>('cpu');
const inputLanguage = ref('auto');
const runtime = computed(() => store.runtimeStatus);
const gpuCapabilities = computed(() => runtime.value?.capabilities);
const canUseGpu = computed(() => !!runtime.value && runtime.value.profile !== 'cpu');
const cpuEngineOptions: AsrEngine[] = ['qwen3-asr', 'sensevoice', 'fun-asr-nano', 'parakeet-ctc-ja', 'openai-api'];
const cpuModels: Partial<Record<AsrEngine, string[]>> = {
  'parakeet-ctc-ja': ['nvidia/parakeet-tdt-0.6b-v3', 'nvidia/parakeet-tdt_ctc-0.6b-ja', HAAS_MODEL_ID],
  'qwen3-asr': ['Qwen/Qwen3-ASR-0.6B', 'Qwen/Qwen3-ASR-1.7B'],
  'fun-asr-nano': ['FunAudioLLM/Fun-ASR-Nano-2512'],
};
const engineOptions = computed(() => {
  if (computeBackend.value === 'cpu') return cpuEngineOptions;
  return engineIds.filter(id => {
    const supported = id === 'openai-api' ? gpuCapabilities.value?.remote_asr_engines : gpuCapabilities.value?.local_asr_engines;
    return !supported || supported.includes(id);
  });
});
const modelOptions = computed(() => {
  const gpuModels: Partial<Record<AsrEngine, string[]>> = {
    'faster-whisper': gpuCapabilities.value?.faster_whisper_model_ids,
    'qwen3-asr': gpuCapabilities.value?.qwen3_asr_model_ids,
    sensevoice: gpuCapabilities.value?.sensevoice_model_ids,
    'fun-asr-nano': gpuCapabilities.value?.fun_asr_model_ids,
    'parakeet-ctc-ja': gpuCapabilities.value?.parakeet_model_ids,
  };
  const available = (computeBackend.value === 'cpu' ? cpuModels : gpuModels)[engine.value];
  const options = [...(available?.length ? available : asrEngines[engine.value].models)];
  if (engine.value === 'openai-api') {
    const saved = config.value?.transcription?.openai_transcription_model;
    if (saved && !options.includes(saved)) options.push(saved);
  }
  if (computeBackend.value === 'gpu') return options.filter(id => id !== HAAS_MODEL_ID);
  return options;
});
const modelCapabilities = computed(() => runtime.value?.asr_capabilities?.asr_model_capabilities
  ?? gpuCapabilities.value?.asr_model_capabilities);
const fixedLanguage = computed(() => {
  const model = asrModel.value;
  const capability = findAsrCapability(modelCapabilities.value, model);
  if (capability?.language_mode === 'fixed') return capability.default_language;
  if ([HAAS_MODEL_ID, 'nvidia/parakeet-tdt_ctc-0.6b-ja', 'grider-transwithai/parakeet-ctc-1.1b-ja'].includes(model)) return 'ja';
  if (model === 'nvidia/parakeet-tdt_ctc-1.1b') return 'en';
  return '';
});
const inputLanguageOptions = computed(() => languageOptionsForModel(modelCapabilities.value, asrModel.value)
  .filter(option => !fixedLanguage.value || option.value === fixedLanguage.value));

watch([config, fieldsLocked, engineOptions, modelOptions, inputLanguageOptions], () => {
  if (!config.value || fieldsLocked.value) return;
  if (!engineOptions.value.includes(engine.value)) engine.value = engineOptions.value[0] ?? 'openai-api';
  if (!modelOptions.value.includes(asrModel.value)) asrModel.value = modelOptions.value[0] ?? '';
  if (!inputLanguageOptions.value.some(option => option.value === inputLanguage.value)) {
    inputLanguage.value = fixedLanguage.value || String(inputLanguageOptions.value[0]?.value ?? 'auto');
  }
});

const customModels = computed<{ name: string; model_name?: string }[]>(() => config.value?.translation?.custom_models || []);
const translationServices = computed(() => [
  { value: 'llama', label: '本機翻譯（llama.cpp）' },
  { value: 'gpt', label: 'OpenAI／OpenAI 相容服務' },
  { value: 'gemini', label: 'Google Gemini' },
  ...customModels.value.map(item => ({ value: `custom:${item.name}`, label: `自訂：${item.name}` })),
]);
const targetLanguages = [
  ['Traditional Chinese', '繁體中文'], ['Simplified Chinese', '簡體中文'],
  ['English', '英文'], ['Japanese', '日文'], ['Korean', '韓文'],
  ['French', '法文'], ['German', '德文'], ['Spanish', '西班牙文'],
  ['Italian', '義大利文'], ['Portuguese', '葡萄牙文'], ['Russian', '俄文'],
  ['Arabic', '阿拉伯文'], ['Hindi', '印地文'], ['Thai', '泰文'],
  ['Vietnamese', '越南文'], ['Indonesian', '印尼文'], ['Turkish', '土耳其文'],
];
const translationBackend = ref('gpt');
const gptModel = ref('');
const geminiModel = ref('');
const targetLanguage = ref('Traditional Chinese');
const isCustomTranslation = computed(() => translationBackend.value.startsWith('custom:'));
const customModelName = computed(() => {
  const name = translationBackend.value.slice('custom:'.length);
  return customModels.value.find(item => item.name === name)?.model_name || name;
});

onMounted(async () => {
  if (conversion.phase !== 'starting' && !store.isRunning && !conversion.isStopping) void store.syncRunningState();
  try {
    const [loaded] = await Promise.all([
      store.loadConfig(true, { quiet: true }),
      Promise.resolve().then(() => store.loadRuntimeStatus()).catch(() => undefined),
    ]);
    if (!loaded) throw new Error();
    const cfg = store.config;
    const settings = cfg.transcription;
    computeBackend.value = canUseGpu.value &&
      (settings?.asr_compute_backend === 'gpu' || (settings?.asr_compute_backend !== 'cpu' && runtime.value?.effective_asr_compute_backend === 'gpu'))
      ? 'gpu' : 'cpu';
    engine.value = engineIds.slice(1).find(id => settings?.[asrEngines[id].flags]) ?? 'faster-whisper';
    for (const id of engineIds) models[id] = settings?.[asrEngines[id].key] || asrEngines[id].models[0];
    if (models['qwen3-asr'] === 'neosophie/Qwen3-ASR-1.7B-JA') models['qwen3-asr'] = 'jaykwok/Qwen3-ASR-1.7B-JA-Anime-Galgame';
    const language = String(settings?.language || 'auto').toLowerCase();
    inputLanguage.value = ({ zh: 'zh-tw', 'zh-hant': 'zh-tw', 'zh-hans': 'zh-cn', tl: 'fil' } as Record<string, string>)[language] || language;

    const translation = cfg.translation;
    const backend = translation?.backend || 'gpt';
    bilingual.value = backend !== 'none';
    translationBackend.value = ['llama', 'localllm'].includes(backend) ? 'llama'
      : backend === 'gemini' || backend.startsWith('custom:') ? backend : 'gpt';
    gptModel.value = translation?.gpt_model || 'gpt-4o-mini';
    geminiModel.value = translation?.gemini_model || 'gemini-2.5-flash-lite';
    targetLanguage.value = translation?.target_language || 'Traditional Chinese';
    config.value = cfg;
  } catch {
    inputError.value = '無法讀取辨識與翻譯設定，請確認程式正在執行後重新開啟此頁。';
  }
});

watch(filePath, () => {
  sourceCheck.value = null;
  inputError.value = '';
});

type MediaPickerBridge = { chooseLocalFile?: (callback: (path: string) => void) => void };

async function chooseFile() {
  if (picking.value) return;
  inputError.value = '';
  const bridge = (window as Window & { pyqt?: MediaPickerBridge }).pyqt;
  if (!bridge?.chooseLocalFile && !picker.available.value) {
    browserPicker.value?.click();
    return;
  }
  picking.value = true;
  try {
    const selected = bridge?.chooseLocalFile
      ? await new Promise<string>(resolve => bridge.chooseLocalFile!(resolve))
      : await picker.pickFile('選擇影音檔案', '影音檔案 (' + mediaExtensions.map(ext => '*.' + ext).join(' ') + ')');
    if (selected?.trim()) {
      filePath.value = selected.trim();
      pathInput.value?.focus();
    }
  } catch {
    inputError.value = '無法開啟檔案選擇器，請手動輸入完整檔案路徑。';
  } finally {
    picking.value = false;
  }
}

function handleBrowserFile(event: Event) {
  const input = event.target as HTMLInputElement;
  const file = input.files?.[0] as (File & { path?: string }) | undefined;
  input.value = '';
  if (!file) return;
  if (file.path) filePath.value = file.path;
  else inputError.value = '瀏覽器無法提供完整檔案路徑，請手動輸入執行程式的電腦上的路徑。';
  pathInput.value?.focus();
}

async function checkFile() {
  const path = filePath.value.trim();
  if (!path || checking.value) return;
  checking.value = true;
  sourceCheck.value = null;
  try {
    sourceCheck.value = await readinessApi.checkSource({ source: 'file', value: path });
  } catch {
    sourceCheck.value = { status: 'error', message: '無法檢查檔案，請確認程式正在執行後再試。' };
  } finally {
    checking.value = false;
  }
}

async function startConversion() {
  const path = filePath.value.trim();
  const trimmedOutputPath = outputPath.value.trim();
  if (!path || !config.value || fieldsLocked.value || store.isRunning || checking.value) return;
  inputError.value = '';
  if (trimmedOutputPath && !/\.srt$/i.test(trimmedOutputPath)) {
    inputError.value = '輸出路徑的副檔名必須是 .srt。';
    return;
  }

  if (!asrModel.value || !engineOptions.value.includes(engine.value)) {
    inputError.value = '請選擇可用的辨識引擎與模型。';
    return;
  }
  const translate = bilingual.value;
  const backend = translate ? translationBackend.value : 'none';
  const cloudModel = backend === 'gemini' ? { gemini_model: geminiModel.value.trim() }
    : backend.startsWith('custom:') ? { gpt_model: customModelName.value }
    : backend === 'gpt' ? { gpt_model: gptModel.value.trim() } : {};
  if (Object.values(cloudModel).includes('')) {
    inputError.value = '請輸入翻譯模型名稱。';
    return;
  }
  const language = fixedLanguage.value || inputLanguage.value;
  conversion.phase = 'starting';
  conversion.count = 0;
  conversion.preview = [];
  conversion.outputPath = trimmedOutputPath;
  conversion.message = '';
  try {
    const result = await translationApi.start({
      audio_source: 'file',
      url: path,
      translation_enabled: translate,
      translation_backend: backend,
      transcription_engine: engine.value,
      model: asrModel.value,
      input_language: language,
      target_language: translate ? targetLanguage.value : undefined,
      ...cloudModel,
      override_config: {
        transcription: {
          backend: engine.value,
          asr_compute_backend: computeBackend.value,
          language,
          use_faster_whisper: engine.value === 'faster-whisper',
          use_qwen3_asr: engine.value === 'qwen3-asr',
          use_sensevoice_asr: engine.value === 'sensevoice',
          use_fun_asr: engine.value === 'fun-asr-nano',
          use_nemo_asr: engine.value === 'parakeet-ctc-ja',
          use_openai_transcription_api: engine.value === 'openai-api',
          use_simul_streaming: false,
          [asrEngines[engine.value].key]: asrModel.value,
        },
        translation: {
          backend,
          target_language: targetLanguage.value,
          ...cloudModel,
        },
        output: {
          output_srt: true,
          output_dir: store.config?.output?.output_dir || 'output',
        },
        output_notification: {
          output_file_path: trimmedOutputPath,
          hide_transcribe_result: false,
        },
      },
    }, true);
    if (!result.success || !result.task_id) throw new Error(result.message || '無法啟動轉檔。');

    conversion.taskId = result.task_id;
    conversion.outputPath = result.output_file_path || trimmedOutputPath;
    store.currentTaskId = result.task_id;
    store.currentUrl = path;
    store.subtitles = [];
    store.errorMessage = '';
    store.statusMessage = '';
    store.asrReady = false;
    store.isRunning = true;
    conversion.phase = 'running';

    // 同步觀察新增的字幕，包含預覽清單淘汰第 101 筆字幕前的瞬間。
    const stopCounting = watch(() => store.subtitles.length, (length, previous) => {
      if (fileTaskRunning.value && length > previous) conversion.count += length - previous;
    }, { flush: 'sync' });

    function finish(phase: 'completed' | 'stopped' | 'error', message = '') {
      conversion.preview = store.subtitles.slice(-12);
      conversion.phase = phase;
      conversion.message = message;
      stopCounting();
      stopObserving();
      stopWatchingTask();
    }

    const stopObserving = translationApi.observeTaskStatus(result.task_id, event => {
      try {
        const status = JSON.parse(event.data);
        if (status.status === 'completed') {
          if (!result.output_file_path && typeof status.output_file_path === 'string' && status.output_file_path) {
            conversion.outputPath = status.output_file_path;
          }
          finish(conversion.isStopping ? 'stopped' : 'completed');
        } else if (status.status === 'stopped' || status.status === 'error') {
          finish(status.status, status.status === 'error' ? status.message || '轉檔失敗。' : '');
        }
      } catch {
        // 忽略格式錯誤的狀態事件，讓後續事件繼續更新任務。
      }
    });

    let attemptedReconnect = false;
    const stopWatchingTask = watch(fileTaskRunning, async (running, wasRunning) => {
      if (!wasRunning || running) return;
      if (!conversion.isStopping && !attemptedReconnect && store.errorMessage === 'SSE 連接中斷') {
        attemptedReconnect = true;
        await store.syncRunningState();
        if (conversion.phase !== 'running' || conversion.taskId !== result.task_id) return;
        if (fileTaskRunning.value) {
          if (store.errorMessage === 'SSE 連接中斷') store.clearError();
          return;
        }
      }
      if (conversion.isStopping) finish('stopped');
      else finish(store.errorMessage ? 'error' : 'stopped', store.errorMessage);
    });

    store.connectEventSource(result.task_id);
    void store.markSessionStarted();
  } catch (error: unknown) {
    const failure = error as { response?: { data?: { detail?: unknown } }; message?: string };
    const detail = failure.response?.data?.detail;
    conversion.phase = 'error';
    conversion.message = typeof detail === 'string' ? detail : failure.message || '無法啟動轉檔。';
    void store.syncRunningState();
  }
}

async function stopConversion() {
  if (!fileTaskRunning.value || conversion.isStopping) return;
  conversion.isStopping = true;
  inputError.value = '';
  if (store.errorMessage.startsWith('停止失敗：')) store.clearError();
  try {
    if (await store.stopTranslation()) {
      conversion.phase = 'stopped';
      conversion.message = '';
    } else {
      inputError.value = store.errorMessage;
    }
  } finally {
    conversion.isStopping = false;
  }
}
</script>

<template>
  <div class="fw-page commercial-page mx-auto w-full min-w-0 max-w-4xl space-y-5 break-words p-4 pb-10 text-white sm:p-8">
    <header class="fw-page-header">
      <h1 class="text-2xl font-semibold tracking-tight sm:text-3xl">影音轉 SRT</h1>
      <p class="mt-2 text-sm leading-relaxed text-white/65">將本機影片或音訊檔案轉錄或翻譯為 .srt 字幕檔。</p>
    </header>

    <section :class="panelClass" aria-labelledby="file-srt-source">
      <h2 id="file-srt-source" class="text-lg font-semibold">選取影音檔案</h2>
      <label for="file-srt-input" class="commercial-field-label">影音檔案路徑</label>
      <div class="flex min-w-0 flex-wrap gap-2">
        <input id="file-srt-input" ref="pathInput" v-model="filePath" type="text" :class="[fieldClass, 'sm:w-auto sm:flex-1']"
          placeholder="輸入本機影片或音檔的完整路徑" :disabled="fieldsLocked || checking" spellcheck="false" />
        <button type="button" :class="buttonClass" :disabled="fieldsLocked || checking || picking" @click="chooseFile">選擇檔案</button>
        <button type="button" :class="buttonClass" :disabled="fieldsLocked || checking || picking || !filePath.trim()" @click="checkFile">
          {{ checking ? '檢查中…' : '檢查檔案' }}
        </button>
      </div>
      <input ref="browserPicker" type="file" :accept="mediaExtensions.map(ext => '.' + ext).join(',')" class="hidden" @change="handleBrowserFile" />
      <div v-if="sourceCheck" role="status" class="rounded-xl border p-3 text-sm"
        :class="sourceCheck.status === 'ready' ? 'border-emerald-400/30 text-emerald-200' : sourceCheck.status === 'error' ? 'border-red-400/30 text-red-200' : 'border-amber-400/30 text-amber-200'">
        <p class="font-semibold">{{ sourceCheck.status === 'ready' ? '檔案可讀取' : sourceCheck.status === 'error' ? '檔案檢查失敗' : '檔案需要確認' }}</p>
        <p>{{ sourceCheck.message }}</p>
        <p v-if="sourceCheck.recovery" class="mt-1">{{ sourceCheck.recovery }}</p>
      </div>
    </section>

    <section :class="panelClass" aria-labelledby="file-srt-asr">
      <h2 id="file-srt-asr" class="text-lg font-semibold">語音辨識設定</h2>
      <fieldset class="grid min-w-0 gap-4 sm:grid-cols-2" :disabled="fieldsLocked || !config" aria-labelledby="file-srt-asr">
        <label class="block min-w-0">
          <span class="commercial-field-label">運算模式</span>
          <select v-model="computeBackend" :class="fieldClass" :disabled="!canUseGpu">
            <option value="cpu">CPU</option>
            <option v-if="canUseGpu" value="gpu">GPU</option>
          </select>
        </label>
        <label class="block min-w-0">
          <span class="commercial-field-label">辨識引擎</span>
          <select v-model="engine" :class="fieldClass">
            <option v-for="id in engineOptions" :key="id" :value="id">{{ asrEngines[id].label }}</option>
          </select>
        </label>
        <label class="block min-w-0">
          <span class="commercial-field-label">辨識模型</span>
          <select v-model="asrModel" :class="fieldClass">
            <option v-for="id in modelOptions" :key="id" :value="id">{{ asrModelLabel(id) }}</option>
          </select>
        </label>
        <label class="block min-w-0">
          <span class="commercial-field-label">輸入語言</span>
          <select v-model="inputLanguage" :class="fieldClass" :disabled="!!fixedLanguage">
            <option v-for="option in inputLanguageOptions" :key="String(option.value)" :value="option.value">{{ option.label }}</option>
          </select>
          <span v-if="fixedLanguage" class="mt-1 block text-xs text-white/65">此模型僅支援此語言。</span>
        </label>
      </fieldset>
    </section>

    <section :class="panelClass" aria-labelledby="file-srt-settings">
      <h2 id="file-srt-settings" class="text-lg font-semibold">字幕與翻譯設定</h2>
      <fieldset class="min-w-0 space-y-2" :disabled="fieldsLocked || !config">
        <legend class="commercial-field-label">字幕輸出模式</legend>
        <label class="flex min-w-0 items-start gap-2 text-sm">
          <input v-model="bilingual" name="file-srt-output-mode" class="mt-0.5 shrink-0 accent-blue-500" type="radio" :value="true" />
          <span>雙語字幕（原文＋翻譯）</span>
        </label>
        <label class="flex min-w-0 items-start gap-2 text-sm">
          <input v-model="bilingual" name="file-srt-output-mode" class="mt-0.5 shrink-0 accent-blue-500" type="radio" :value="false" />
          <span>僅原文轉錄（純原文 SRT）</span>
        </label>
      </fieldset>
      <fieldset v-if="bilingual" class="grid min-w-0 gap-4 sm:grid-cols-2" :disabled="fieldsLocked || !config" aria-label="翻譯設定">
        <label class="block min-w-0">
          <span class="commercial-field-label">翻譯服務</span>
          <select v-model="translationBackend" :class="fieldClass">
            <option v-if="isCustomTranslation && !translationServices.some(service => service.value === translationBackend)" :value="translationBackend">自訂：{{ customModelName }}</option>
            <option v-for="service in translationServices" :key="service.value" :value="service.value">{{ service.label }}</option>
          </select>
        </label>
        <div v-if="translationBackend === 'llama'" class="min-w-0">
          <span class="commercial-field-label">翻譯模型</span>
          <span v-if="fieldsLocked" class="text-sm text-white/65">使用本機模型</span>
          <RouterLink v-else to="/local-translation" class="text-sm text-sky-300 underline">前往本地翻譯引擎查看模型</RouterLink>
        </div>
        <label v-else-if="translationBackend === 'gemini'" class="block min-w-0">
          <span class="commercial-field-label">翻譯模型</span>
          <input v-model="geminiModel" type="text" :class="fieldClass" spellcheck="false" />
        </label>
        <label v-else class="block min-w-0">
          <span class="commercial-field-label">翻譯模型</span>
          <input v-if="isCustomTranslation" :value="customModelName" type="text" :class="fieldClass" readonly />
          <input v-else v-model="gptModel" type="text" :class="fieldClass" spellcheck="false" />
        </label>
        <label class="block min-w-0">
          <span class="commercial-field-label">目標語言</span>
          <select v-model="targetLanguage" :class="fieldClass">
            <option v-if="!targetLanguages.some(([value]) => value === targetLanguage)" :value="targetLanguage">沿用目前設定的語言</option>
            <option v-for="[value, label] in targetLanguages" :key="value" :value="value">{{ label }}</option>
          </select>
        </label>
      </fieldset>
      <div>
        <label for="file-srt-output" class="commercial-field-label">SRT 輸出路徑（選填）</label>
        <input id="file-srt-output" v-model="outputPath" type="text" :class="fieldClass"
          placeholder="留空將自動儲存至 app/output/YYYYMMDD_HHMMSS.srt" :disabled="fieldsLocked" spellcheck="false" />
      </div>
    </section>

    <section :class="panelClass" aria-labelledby="file-srt-run">
      <h2 id="file-srt-run" class="text-lg font-semibold">執行控制與即時預覽</h2>
      <p v-if="otherTaskRunning" role="status" class="rounded-xl border border-amber-400/30 bg-amber-400/5 p-3 text-sm text-amber-200">
        目前有進行中的轉譯任務，請先停止後再進行檔案轉檔
      </p>
      <div class="flex flex-wrap items-center gap-3">
        <button v-if="fileTaskRunning || conversion.isStopping" type="button" :class="buttonClass" :disabled="conversion.isStopping" @click="stopConversion">
          {{ conversion.isStopping ? '停止中…' : '停止轉檔' }}
        </button>
        <button v-else type="button" class="rounded-xl bg-blue-600 px-4 py-2.5 text-sm font-semibold hover:bg-blue-500 disabled:cursor-not-allowed disabled:opacity-50"
          :disabled="fieldsLocked || store.isRunning || !config || !filePath.trim() || checking || picking" @click="startConversion">
          {{ conversion.phase === 'starting' ? '啟動中…' : '開始轉成 SRT' }}
        </button>
        <span v-if="conversion.phase === 'running'" class="rounded-full bg-blue-500/15 px-3 py-1 text-xs text-blue-200">轉檔中</span>
        <span v-if="conversion.phase === 'running'" class="text-sm text-white/65">已產生 {{ conversion.count }} 句字幕</span>
      </div>
      <p v-if="inputError" role="alert" class="text-sm text-red-200">{{ inputError }}</p>
      <p v-if="conversion.phase === 'error'" role="alert" class="text-sm text-red-200">{{ conversion.message }}</p>
      <p v-if="conversion.phase === 'stopped'" role="status" class="text-sm text-white/65">轉檔已停止。已產生 {{ conversion.count }} 句字幕。</p>
      <div v-if="conversion.phase === 'completed'" role="status" class="rounded-xl border border-emerald-400/30 bg-emerald-500/10 p-3 text-sm text-emerald-100">
        <p class="font-semibold">✅ 轉檔完成！共產生 {{ conversion.count }} 句字幕</p>
        <p class="mt-1">輸出位置：<code class="break-all">{{ conversion.outputPath || 'app/output/' }}</code></p>
      </div>
      <p v-if="conversion.phase === 'running' && !preview.length" class="text-sm text-white/60">等待辨識產生字幕…</p>
      <ol v-if="preview.length" aria-label="最近字幕" tabindex="0" class="max-h-60 min-w-0 divide-y divide-white/10 overflow-y-auto rounded-xl border border-white/10 bg-slate-950/40 px-3 text-sm">
        <li v-for="(line, index) in preview" :key="index" class="whitespace-pre-wrap break-words py-2">
          <p>{{ line.original }}</p>
          <p v-if="line.translated" class="mt-1 text-blue-200">{{ line.translated }}</p>
        </li>
      </ol>
    </section>
  </div>
</template>
