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
const translationBackend = computed(() => config.value?.translation?.backend || 'gpt');
const canTranslate = computed(() => !!config.value && translationBackend.value !== 'none');
const preview = computed(() => conversion.phase === 'running' ? store.subtitles.slice(-12) : conversion.preview);
const transcription = computed(() => config.value?.transcription || {});
const recognizer = computed(() => {
  const settings = transcription.value;
  if (settings.use_qwen3_asr) return ['Qwen3-ASR', settings.qwen3_asr_model || 'Qwen/Qwen3-ASR-1.7B'];
  if (settings.use_fun_asr) return ['Fun-ASR Nano', settings.fun_asr_model || 'FunAudioLLM/Fun-ASR-Nano-2512'];
  if (settings.use_sensevoice_asr) return ['SenseVoice', settings.sensevoice_model || 'iic/SenseVoiceSmall'];
  if (settings.use_nemo_asr) return ['Parakeet／NeMo', settings.nemo_asr_model || 'nvidia/parakeet-tdt_ctc-0.6b-ja'];
  if (settings.use_openai_transcription_api) return ['OpenAI API', settings.openai_transcription_model || 'whisper-1'];
  if (settings.use_simul_streaming) return [settings.use_faster_whisper ? 'Faster Whisper＋SimulStreaming' : 'SimulStreaming', settings.model || 'base'];
  return ['Faster Whisper', settings.model || 'base'];
});
const language = computed(() => {
  const code = String(transcription.value.language || 'auto');
  if (code === 'auto') return '自動偵測';
  try { return new Intl.DisplayNames(['zh-TW'], { type: 'language' }).of(code) || code; }
  catch { return code; }
});

onMounted(async () => {
  if (conversion.phase !== 'starting' && !store.isRunning && !conversion.isStopping) void store.syncRunningState();
  try {
    if (!(await store.loadConfig(true, { quiet: true }))) throw new Error();
    config.value = store.config;
    bilingual.value = canTranslate.value;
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

  const translate = bilingual.value && canTranslate.value;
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
      translation_backend: translate ? translationBackend.value : 'none',
      override_config: {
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
      <p class="mt-2 text-sm leading-relaxed text-white/65">將本機影片或音訊檔案離線轉錄／翻譯並輸出為 .srt 字幕檔（完成後自動停止）。</p>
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

    <section :class="panelClass" aria-labelledby="file-srt-settings">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <h2 id="file-srt-settings" class="text-lg font-semibold">輸出與辨識設定摘要</h2>
        <RouterLink to="/settings" :class="buttonClass">前往設定</RouterLink>
      </div>
      <dl v-if="config" class="grid min-w-0 gap-3 rounded-xl bg-slate-950/30 p-3 text-sm sm:grid-cols-3">
        <div class="min-w-0"><dt class="text-white/60">辨識引擎</dt><dd class="mt-1">{{ recognizer[0] }}</dd></div>
        <div class="min-w-0"><dt class="text-white/60">辨識模型</dt><dd class="mt-1">{{ recognizer[1] }}</dd></div>
        <div class="min-w-0"><dt class="text-white/60">輸入語言</dt><dd class="mt-1">{{ language }}</dd></div>
      </dl>
      <fieldset class="min-w-0 space-y-2" :disabled="fieldsLocked || !config">
        <legend class="commercial-field-label">字幕輸出模式</legend>
        <label class="flex min-w-0 items-start gap-2 text-sm" :class="{ 'text-white/50': !canTranslate }">
          <input v-model="bilingual" class="mt-0.5 shrink-0 accent-blue-500" type="radio" :value="true" :disabled="!canTranslate" />
          <span>雙語字幕（原文＋翻譯）</span>
        </label>
        <label class="flex min-w-0 items-start gap-2 text-sm">
          <input v-model="bilingual" class="mt-0.5 shrink-0 accent-blue-500" type="radio" :value="false" />
          <span>僅原文轉錄（純原文 SRT）</span>
        </label>
        <p v-if="config && !canTranslate" class="text-sm text-amber-200">請在設定中選擇翻譯後端，即可使用雙語字幕。</p>
        <p v-else-if="config && bilingual" class="text-sm text-white/60">雙語字幕使用目前設定的翻譯服務。雲端翻譯需要網路連線。</p>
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
