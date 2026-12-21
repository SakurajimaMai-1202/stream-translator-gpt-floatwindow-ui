import { defineStore } from 'pinia';
import { ref, computed, watch } from 'vue';
import { translationApi, configApi, runtimeApi, type Config, type AudioSource, type RuntimeStatus, type SubtitleLatencyTrace, type LatencyWindowSnapshot } from '../services/api';
import { CPU_ONLY_PARAKEET_MODELS, DEFAULT_GEMINI_ASR_MODEL, getAsrEngine, migrateAsrSettings, PARAKEET_V3_MODEL_ID, QWEN_ASR_MODELS, SENSEVOICE_MODEL_ID } from '../utils/asrCapabilities';

export interface HomeInputState {
  urlInput: string;
  audioSource: AudioSource;
  selectedDeviceIndex: number | null;
  selectedTranscriptionEngine: string;
  selectedQwen3AsrModel: string;
  selectedInputLanguage: string;
  selectedOutputLanguage: string;
  selectedBackend: string;
  translationEnabled: boolean;
}

export interface SubtitleLine {
  id: string;
  segment_id?: number | string;
  session_id?: string;
  revision?: number;
  state?: 'provisional' | 'final' | 'cancelled';
  original: string;
  translated: string;
  timestamp: number; // 前端接收時間
  backend_timestamp?: string; // 後端傳來的字串時間戳 (00:00:01 -> 00:00:03)
  asr_latency_ms?: number | null;
  llm_latency_ms?: number | null;
  translation_retry_ms?: number | null;
  translation_retry_count?: number;
  translation_status?: 'failed' | 'timeout' | null;
  translation_queue_latency_ms?: number | null;
  total_latency_ms?: number | null;
  latency_trace?: SubtitleLatencyTrace;
  latency_window?: LatencyWindowSnapshot;
}

const SUBTITLE_TIMESTAMP_DRIFT_MS = 50;

function parseSubtitleClock(value: string): number | null {
  const match = value.trim().match(/^(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})$/);
  if (!match) return null;
  const milliseconds = Number(match[4].padEnd(3, '0'));
  return (((Number(match[1]) * 60 + Number(match[2])) * 60) + Number(match[3])) * 1000 + milliseconds;
}

function parseSubtitleRange(value: string): [number, number] | null {
  const match = value.match(/(\d{1,2}:\d{2}:\d{2}[,.]\d{1,3})\s*(?:-->|->|→)\s*(\d{1,2}:\d{2}:\d{2}[,.]\d{1,3})/);
  if (!match) return null;
  const start = parseSubtitleClock(match[1]);
  const end = parseSubtitleClock(match[2]);
  return start == null || end == null ? null : [start, end];
}

function subtitleTimesNearlyMatch(left: string, right: string): boolean {
  const leftRange = parseSubtitleRange(left);
  const rightRange = parseSubtitleRange(right);
  return !!leftRange && !!rightRange
    && Math.abs(leftRange[0] - rightRange[0]) <= SUBTITLE_TIMESTAMP_DRIFT_MS
    && Math.abs(leftRange[1] - rightRange[1]) <= SUBTITLE_TIMESTAMP_DRIFT_MS;
}

export const useTranslationStore = defineStore('translation', () => {
  // State
  const isRunning = ref(false);
  const asrReady = ref(false);
  const currentUrl = ref('');
  const currentTaskId = ref('');
  const subtitles = ref<SubtitleLine[]>([]);
  const config = ref<Config>({
    general: {},
    server: {},
    input: {},
    audio_slicing_vad: {},
    transcription: {},
    translation: {},
    terminology: {},
    output: {},
    output_notification: {},
    ui: {}
  });
  // The pending-session banner compares the server's saved config only, kept apart from
  // `config` so sync echoes never roll back selections being edited on Home.
  const sessionServerConfig = ref<{ translation?: unknown; transcription?: unknown } | null>(null);
  const appliedSessionSnapshot = ref('');
  // Key-sorted so REST and SSE serializations of the same config compare equal.
  function stableStringify(value: unknown): string {
    if (Array.isArray(value)) return `[${value.map(stableStringify).join(',')}]`;
    if (value && typeof value === 'object') {
      return `{${Object.keys(value as object).sort()
        .map(key => `${JSON.stringify(key)}:${stableStringify((value as Record<string, unknown>)[key])}`).join(',')}}`;
    }
    return JSON.stringify(value) ?? 'null';
  }
  const sessionFingerprint = computed(() => sessionServerConfig.value ? stableStringify(sessionServerConfig.value) : '');
  const hasPendingSessionChanges = computed(() => isRunning.value
    && Boolean(appliedSessionSnapshot.value)
    && Boolean(sessionFingerprint.value)
    && sessionFingerprint.value !== appliedSessionSnapshot.value);
  // Stopping invalidates the baseline; starting requires a successful config load.
  watch(isRunning, (running) => {
    if (!running) appliedSessionSnapshot.value = '';
  }, { flush: 'sync' });

  const errorMessage = ref('');
  const statusMessage = ref('');
  const asrSlowNotice = ref('');
  let asrSlowNoticeTaskId = '';
  const runtimeStatus = ref<RuntimeStatus | null>(null);
  const runtimeStatusError = ref('');

  // 首頁輸入狀態持久化（避免從設定頁返回時被覆蓋）
  const isConfigInitialized = ref(false);
  const homeInputState = ref<HomeInputState>({
    urlInput: '',
    audioSource: 'url',
    selectedDeviceIndex: null,
    selectedTranscriptionEngine: 'qwen3-asr',
    selectedQwen3AsrModel: 'Qwen/Qwen3-ASR-1.7B',
    selectedInputLanguage: 'auto',
    selectedOutputLanguage: 'Traditional Chinese',
    selectedBackend: 'gpt',
    translationEnabled: true
  });

  let eventSource: EventSource | null = null;
  let connectedTaskId = '';
  let broadcastChannel: BroadcastChannel | null = null;

  // 初始化 BroadcastChannel
  try {
    broadcastChannel = new BroadcastChannel('subtitle-updates');
  } catch (error) {
    console.error('BroadcastChannel 初始化失敗:', error);
  }

  function broadcastSubtitle(subtitle: SubtitleLine) {
    if (!broadcastChannel) return;
    try {
      // BroadcastChannel cannot clone nested Vue reactive proxies.
      const payload = JSON.parse(JSON.stringify(subtitle)) as SubtitleLine;
      broadcastChannel.postMessage(payload);
    } catch (error) {
      console.warn('[BroadcastChannel] 字幕廣播失敗:', error);
    }
  }

  // Computed
  const latestSubtitle = computed(() => {
    return subtitles.value.length > 0
      ? subtitles.value[subtitles.value.length - 1]
      : null;
  });

  // Actions
  async function loadConfig(force = false, options: { quiet?: boolean } = {}) {
    try {
      config.value = await configApi.getConfig(force);
      return true;
    } catch (error: any) {
      if (!options.quiet) errorMessage.value = `載入配置失敗: ${error.message}`;
    }
  }

  // Pass a config snapshot from a sync event, or omit it to fetch the saved config quietly.
  // The first successful read while a session runs without a baseline becomes the baseline.
  async function refreshSessionServerConfig(snapshot?: Config | null): Promise<boolean> {
    let source = snapshot;
    if (!source) {
      try { source = await configApi.getConfig(true); } catch { return false; }
    }
    sessionServerConfig.value = { translation: source.translation, transcription: source.transcription };
    if (isRunning.value && !appliedSessionSnapshot.value) appliedSessionSnapshot.value = sessionFingerprint.value;
    return true;
  }

  async function markSessionStarted() {
    appliedSessionSnapshot.value = '';
    if (await refreshSessionServerConfig()) appliedSessionSnapshot.value = sessionFingerprint.value;
  }

  async function loadRuntimeStatus(refresh = false) {
    try {
      runtimeStatus.value = await runtimeApi.getStatus(refresh);
      runtimeStatusError.value = '';
    } catch (error: any) {
      runtimeStatusError.value = error?.message || 'Failed to load runtime status';
    }
  }

  async function saveConfig(newConfig: Config) {
    try {
      config.value = await configApi.updateConfig(newConfig);
      statusMessage.value = '配置已儲存';
      setTimeout(() => statusMessage.value = '', 3000);
    } catch (error: any) {
      errorMessage.value = `儲存配置失敗: ${error.message}`;
      throw error;
    }
  }

  async function resetConfig() {
    try {
      config.value = await configApi.resetConfig();
      statusMessage.value = '設定已重置為預設值';
      setTimeout(() => statusMessage.value = '', 3000);
    } catch (error: any) {
      errorMessage.value = `重置設定失敗: ${error.message}`;
      throw error;
    }
  }

  async function exportConfig() {
    try {
      await configApi.exportConfig();
      statusMessage.value = '設定已匯出';
      setTimeout(() => statusMessage.value = '', 3000);
    } catch (error: any) {
      errorMessage.value = `匯出設定失敗: ${error.message}`;
      console.error(error);
    }
  }

  async function importConfig(file: File) {
    try {
      config.value = await configApi.importConfig(file);
      statusMessage.value = '設定已匯入';
      setTimeout(() => statusMessage.value = '', 3000);
    } catch (error: any) {
      errorMessage.value = `匯入設定失敗: ${error.message}`;
      console.error(error);
      throw error;
    }
  }

  function applyConfigSnapshot(snapshot: Config) {
    configApi.applySnapshot(snapshot);
    config.value = snapshot;
  }

  function applyConfigSections(sections: Config) {
    for (const [section, value] of Object.entries(sections)) {
      config.value[section] = value;
    }
  }

  async function startTranslation(url: string) {
    try {
      statusMessage.value = '';
      const saved = config.value.transcription ?? {};
      const runtime = runtimeStatus.value;
      const cpu = runtime?.profile === 'cpu' || saved.asr_compute_backend === 'cpu'
        || (saved.asr_compute_backend !== 'gpu' && runtime?.effective_asr_compute_backend === 'cpu');
      const transcription = migrateAsrSettings(saved, cpu ? 'cpu' : 'gpu', runtime?.capabilities.parakeet_model_ids);
      const engine = getAsrEngine(transcription);
      const qwenModel = QWEN_ASR_MODELS.find(id => id === transcription.qwen3_asr_model) ?? QWEN_ASR_MODELS[0];
      const parakeetModel = [PARAKEET_V3_MODEL_ID, ...CPU_ONLY_PARAKEET_MODELS]
        .find(id => id === transcription.nemo_asr_model) ?? PARAKEET_V3_MODEL_ID;
      const models = {
        'qwen3-asr': qwenModel,
        sensevoice: SENSEVOICE_MODEL_ID,
        'parakeet-ctc-ja': parakeetModel,
        'openai-api': typeof transcription.openai_transcription_model === 'string' ? transcription.openai_transcription_model : 'whisper-1',
        'gemini-api': (typeof transcription.gemini_transcription_model === 'string' && transcription.gemini_transcription_model.trim()) || DEFAULT_GEMINI_ASR_MODEL,
      };
      const response = await translationApi.start({
        audio_source: 'url',
        url: url,
        model: models[engine],
        transcription_engine: engine,
        qwen3_asr_model: engine === 'qwen3-asr' ? qwenModel : undefined,
        sensevoice_model: engine === 'sensevoice' ? models.sensevoice : undefined,
        nemo_asr_model: engine === 'parakeet-ctc-ja' ? models[engine] : undefined,
        input_language: typeof transcription.language === 'string' ? transcription.language : undefined,
        override_config: { transcription },
        target_language: config.value.translation?.target_language,
        gpt_model: config.value.translation?.gpt_model
      });
      currentUrl.value = url;
      currentTaskId.value = response.task_id;
      isRunning.value = true;
      await markSessionStarted();
      asrReady.value = false;
      subtitles.value = [];
      errorMessage.value = '';

      // 連接 SSE
      connectEventSource(response.task_id);
    } catch (error: any) {
      errorMessage.value = `啟動失敗: ${error.message}`;
      isRunning.value = false;
      asrReady.value = false;
    }
  }

  async function stopTranslation(): Promise<boolean> {
    try {
      if (currentTaskId.value) {
        await translationApi.stop(currentTaskId.value);
      }
    } catch (error: any) {
      if (error?.response?.status !== 404) {
        const message = error?.response?.data?.detail || error?.message || '請再試一次';
        errorMessage.value = `停止失敗：${message}`;
        return false;
      }
    }

    disconnectEventSource();
    isRunning.value = false;
    asrReady.value = false;
    currentUrl.value = '';
    currentTaskId.value = '';
    statusMessage.value = '';
    if (errorMessage.value.startsWith('停止失敗：')) errorMessage.value = '';
    return true;
  }

  async function saveConfigSection(section: string, sectionConfig: any) {
    try {
      const updatedSection = await configApi.updateSection(section, sectionConfig);
      config.value[section] = updatedSection;
      if (errorMessage.value.startsWith(`儲存 ${section} 設定失敗:`)) errorMessage.value = '';
      return updatedSection;
    } catch (error: any) {
      errorMessage.value = `儲存 ${section} 設定失敗: ${error.message}`;
      throw error;
    }
  }

  let failedReconciles = 0;
  let retryTimer: ReturnType<typeof setTimeout> | undefined;

  function resetReconciliation() {
    failedReconciles = 0;
    if (retryTimer !== undefined) clearTimeout(retryTimer);
    retryTimer = undefined;
  }

  async function syncRunningState() {
    const source = eventSource;
    try {
      const wasRunning = isRunning.value;
      const status = await translationApi.getStatus();
      if (source !== eventSource) return;
      resetReconciliation();
      const runningTask = status.tasks?.find((task: any) => task.is_running) || null;

      if (runningTask) {
        isRunning.value = true;
        if (!wasRunning) await refreshSessionServerConfig();
        asrReady.value = !!runningTask.asr_ready;
        currentTaskId.value = runningTask.task_id || '';
        currentUrl.value = runningTask.url || currentUrl.value;

        if (currentTaskId.value && connectedTaskId !== currentTaskId.value) {
          connectEventSource(currentTaskId.value);
        }
      } else {
        isRunning.value = false;
        asrReady.value = false;
        currentUrl.value = '';
        currentTaskId.value = '';
        if (connectedTaskId) {
          disconnectEventSource();
        }
        if (wasRunning) {
          statusMessage.value = '';
        }
      }
    } catch (error: any) {
      if (source && source === eventSource && source.readyState === 0) {
        if (++failedReconciles < 3) {
          if (retryTimer === undefined) {
            retryTimer = setTimeout(() => {
              retryTimer = undefined;
              if (source === eventSource && source.readyState === 0) void syncRunningState();
            }, 2000);
          }
          return;
        }
        disconnectEventSource();
        isRunning.value = false;
        asrReady.value = false;
        currentTaskId.value = '';
        currentUrl.value = '';
        statusMessage.value = '';
        errorMessage.value = 'SSE 連接中斷';
      }
      console.warn('[TranslationStore] 同步執行狀態失敗:', error?.message || error);
    }
  }

  let lastEventTaskId = '';
  let lastEventId = '';

  function connectEventSource(taskId: string) {
    if (connectedTaskId === taskId && eventSource) {
      return;
    }
    if (asrSlowNoticeTaskId !== taskId) asrSlowNotice.value = '';

    if (eventSource) {
      console.log('[SSE] Closing existing EventSource');
      eventSource.close();
    }

    console.log('[SSE] Creating EventSource for task:', taskId);
    // Resume the same task from the last subtitle id so events during an outage replay.
    if (lastEventTaskId !== taskId) {
      lastEventTaskId = taskId;
      lastEventId = '';
    }
    eventSource = translationApi.createEventSource(taskId, lastEventId || undefined);
    resetReconciliation();
    connectedTaskId = taskId;
    const source = eventSource;
    console.log('[SSE] EventSource created, readyState:', eventSource.readyState);

    eventSource.onopen = () => {
      if (source === eventSource) resetReconciliation();
      console.log('[SSE] Connection opened successfully');
    };

    eventSource.addEventListener('subtitle', (event: MessageEvent) => {
      const frontendReceivedAt = performance.now();
      if (source === eventSource && event.lastEventId) lastEventId = event.lastEventId;
      try {
        console.log('[SSE] Received subtitle event:', event.data);
        const data = JSON.parse(event.data);
        console.log('[SSE] Parsed subtitle data:', data);
        const backendTs = data.timestamp || '';

        // Prefer stable segment ids, then exact timestamps. Some containers
        // round the preliminary and translated event one millisecond apart,
        // so use a narrow text + timestamp tolerance as the final fallback.
        let existingIdx = -1;
        if (data.segment_id !== undefined && data.segment_id !== null && data.segment_id !== '') {
          existingIdx = subtitles.value.findIndex(
            (s: SubtitleLine) => s.segment_id !== undefined && String(s.segment_id) === String(data.segment_id)
          );
        }
        if (backendTs) {
          if (existingIdx === -1) {
            existingIdx = subtitles.value.findIndex(
              (s: SubtitleLine) => s.backend_timestamp === backendTs
            );
          }
          if (existingIdx === -1 && String(data.original || '').trim()) {
            existingIdx = subtitles.value.findIndex(
              (s: SubtitleLine) => s.original.trim() === String(data.original).trim()
                && !!s.backend_timestamp
                && subtitleTimesNearlyMatch(s.backend_timestamp, backendTs)
            );
          }
        }

        const incomingState =
          data.state === 'provisional' || data.state === 'final' || data.state === 'cancelled'
            ? data.state
            : undefined;
        const incomingRevision =
          typeof data.revision === 'number' && Number.isFinite(data.revision)
            ? data.revision
            : undefined;
        const incomingSessionId =
          typeof data.session_id === 'string' && data.session_id
            ? data.session_id
            : undefined;

        if (incomingState === 'cancelled') {
          if (existingIdx !== -1) {
            const existing = subtitles.value[existingIdx];
            const revOk =
              existing.revision === undefined ||
              incomingRevision === undefined ||
              incomingRevision >= existing.revision;
            if (existing.state === 'provisional' && revOk) {
              subtitles.value.splice(existingIdx, 1);
              broadcastSubtitle({
                ...existing,
                state: 'cancelled',
                revision: incomingRevision ?? existing.revision,
                session_id: incomingSessionId ?? existing.session_id,
              });
            }
          }
          return;
        }

        if (existingIdx !== -1) {
          const existing = subtitles.value[existingIdx];
          if (existing.state === 'final' && incomingState === 'provisional') {
            return;
          }
          if (
            existing.revision !== undefined &&
            incomingRevision !== undefined &&
            incomingRevision < existing.revision
          ) {
            return;
          }
          // 直接更新該筆（原文或翻譯擴充）
          (subtitles.value[existingIdx] as any).original = data.original || '';
          (subtitles.value[existingIdx] as any).translated = data.translated || '';
          (subtitles.value[existingIdx] as any).segment_id = data.segment_id ?? (subtitles.value[existingIdx] as any).segment_id;
          (subtitles.value[existingIdx] as any).session_id = incomingSessionId ?? existing.session_id;
          (subtitles.value[existingIdx] as any).revision = incomingRevision ?? existing.revision;
          (subtitles.value[existingIdx] as any).state = incomingState ?? existing.state;
          (subtitles.value[existingIdx] as any).backend_timestamp = backendTs || (subtitles.value[existingIdx] as any).backend_timestamp;
          (subtitles.value[existingIdx] as any).asr_latency_ms = data.asr_latency_ms ?? null;
          (subtitles.value[existingIdx] as any).llm_latency_ms = data.llm_latency_ms ?? null;
          subtitles.value[existingIdx].translation_retry_ms = data.translation_retry_ms ?? null;
          subtitles.value[existingIdx].translation_retry_count = data.translation_retry_count ?? 0;
          (subtitles.value[existingIdx] as any).translation_status = data.translation_status ?? null;
          (subtitles.value[existingIdx] as any).translation_queue_latency_ms = data.translation_queue_latency_ms ?? null;
          (subtitles.value[existingIdx] as any).total_latency_ms = data.total_latency_ms ?? null;
          (subtitles.value[existingIdx] as any).latency_trace = data.latency_trace;
          (subtitles.value[existingIdx] as any).latency_window = data.latency_window;
          // 觸發 Vue reactive 更新：重新賍予同一個
          const updated = { ...subtitles.value[existingIdx] };
          subtitles.value.splice(existingIdx, 1, updated);
          console.log('[Store] Updated existing subtitle:', backendTs);
          // 也廣播給其他視窗
          broadcastSubtitle(updated);
        } else {
          const newSubtitle: SubtitleLine = {
            id: `${Date.now()}-${Math.random()}`,
            segment_id: data.segment_id,
            session_id: incomingSessionId,
            revision: incomingRevision,
            state: incomingState,
            original: data.original || '',
            translated: data.translated || '',
            timestamp: Date.now(),
            backend_timestamp: backendTs,
            asr_latency_ms: data.asr_latency_ms ?? null,
            llm_latency_ms: data.llm_latency_ms ?? null,
            translation_retry_ms: data.translation_retry_ms ?? null,
            translation_retry_count: data.translation_retry_count ?? 0,
            translation_status: data.translation_status ?? null,
            translation_queue_latency_ms: data.translation_queue_latency_ms ?? null,
            total_latency_ms: data.total_latency_ms ?? null,
            latency_trace: data.latency_trace,
            latency_window: data.latency_window,
          };
          subtitles.value.push(newSubtitle);
          console.log('[Store] Added new subtitle to store, total:', subtitles.value.length);
          // 廣播給其他視窗
          console.log('[BroadcastChannel] Posting subtitle:', newSubtitle);
          broadcastSubtitle(newSubtitle);
        }

        // 保持最多 100 筆字幕
        if (subtitles.value.length > 100) {
          subtitles.value.shift();
        }
        const traceId = data.latency_trace?.trace_id;
        if (traceId) {
          requestAnimationFrame(() => {
            const target = subtitles.value.find((item) => item.latency_trace?.trace_id === traceId);
            if (!target?.latency_trace) return;
            target.latency_trace.frontend_receipt_to_render_ms = Number((performance.now() - frontendReceivedAt).toFixed(3));
            // This is a timestamp from the browser's own monotonic clock. It is
            // intentionally not subtracted from backend perf_counter values.
            target.latency_trace.frontend_render_confirmed_at = Number(performance.now().toFixed(3));
          });
        }
      } catch (err) {
        console.error('解析字幕事件失敗:', err);
      }
    });

    eventSource.addEventListener('status', (event: MessageEvent) => {
      if (eventSource !== source) return;
      try {
        console.log('[SSE] Received status event:', event.data);
        const data = JSON.parse(event.data);
        const slow = data.asr_slow;
        if (slow?.suggested_model && Number.isFinite(slow.p95_ms) && asrSlowNoticeTaskId !== taskId) {
          asrSlowNoticeTaskId = taskId;
          asrSlowNotice.value = `這台電腦辨識較慢（約 ${(slow.p95_ms / 1000).toFixed(1)} 秒），建議到進階設定改用 Cohere Nano。`;
        }
        if (!slow || typeof data.message === 'string') statusMessage.value = data.message || '';
        if (typeof data.asr_ready === 'boolean') {
          asrReady.value = data.asr_ready;
        }
        if (['completed', 'error', 'stopped'].includes(data.status)) {
          isRunning.value = false;
          asrReady.value = false;
          currentTaskId.value = '';
          currentUrl.value = '';
          if (data.status === 'error' && !errorMessage.value) {
            errorMessage.value = data.message || '未知錯誤';
          }
          disconnectEventSource();
        }
      } catch (err) {
        console.error('解析狀態事件失敗:', err);
      }
    });

    eventSource.addEventListener('error', (event: MessageEvent) => {
      // Named server errors and transport errors share the same event name.
      if (!('data' in event) || eventSource !== source) return;
      try {
        const data = JSON.parse(event.data);
        errorMessage.value = data.message || '未知錯誤';
      } catch (err) {
        errorMessage.value = '無法解析伺服器錯誤訊息';
      }
      isRunning.value = false;
      asrReady.value = false;
      currentTaskId.value = '';
      currentUrl.value = '';
      disconnectEventSource();
    });

    eventSource.onerror = (error) => {
      if ('data' in error || eventSource !== source) return;
      console.error('[SSE] EventSource error:', error);
      console.error('[SSE] EventSource readyState:', eventSource?.readyState);
      // Native retry uses the server's retry delay and retains Last-Event-ID.
      // Only a permanently CLOSED source needs replacement by reconciliation.
      if (source.readyState === 2) disconnectEventSource();
      void syncRunningState();
    };
  }

  function disconnectEventSource() {
    resetReconciliation();
    if (eventSource) {
      eventSource.close();
      eventSource = null;
    }
    connectedTaskId = '';
  }

  function clearError() {
    errorMessage.value = '';
  }

  function clearStatus() {
    statusMessage.value = '';
  }

  function saveHomeInput(state: HomeInputState) {
    homeInputState.value = { ...state };
  }

  return {
    // State
    isRunning,
    asrReady,
    currentUrl,
    currentTaskId,
    subtitles,
    config,
    appliedSessionSnapshot,
    sessionFingerprint,
    hasPendingSessionChanges,
    errorMessage,
    statusMessage,
    asrSlowNotice,
    runtimeStatus,
    runtimeStatusError,
    isConfigInitialized,
    homeInputState,

    // Computed
    latestSubtitle,

    // Actions
    loadConfig,
    markSessionStarted,
    refreshSessionServerConfig,
    applyConfigSnapshot,
    applyConfigSections,
    loadRuntimeStatus,
    saveConfig,
    saveConfigSection,
    resetConfig,
    exportConfig,
    importConfig,
    startTranslation,
    stopTranslation,
    syncRunningState,
    connectEventSource,
    disconnectEventSource,
    clearError,
    clearStatus,
    saveHomeInput
  };
});
