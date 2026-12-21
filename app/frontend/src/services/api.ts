import axios from 'axios';

const API_BASE = '/api';

const CLIENT_ID_STORAGE_KEY = 'stream-translator-client-id';
let cachedClientId = '';
let cachedConfig: Config | null = null;
let pendingConfigRequest: Promise<Config> | null = null;

export function getClientId(): string {
  if (cachedClientId) {
    return cachedClientId;
  }

  try {
    const existing = window.sessionStorage.getItem(CLIENT_ID_STORAGE_KEY);
    if (existing) {
      cachedClientId = existing;
      return cachedClientId;
    }

    cachedClientId = `client-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
    window.sessionStorage.setItem(CLIENT_ID_STORAGE_KEY, cachedClientId);
    return cachedClientId;
  } catch {
    cachedClientId = `client-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
    return cachedClientId;
  }
}

axios.interceptors.request.use((config) => {
  config.headers = config.headers || {};
  config.headers['X-Client-Id'] = getClientId();
  return config;
});

// A LAN / reverse-proxy session can expire or be signed out; send the page back to the login form.
const LOCAL_HOSTS = ['localhost', '127.0.0.1', '::1', '[::1]'];
axios.interceptors.response.use(undefined, (error) => {
  if (error?.response?.status === 401 && !LOCAL_HOSTS.includes(window.location.hostname)) {
    window.location.replace('/login');
  }
  return Promise.reject(error);
});

export interface Config {
  [key: string]: any;
}

export interface SubtitleLatencyTrace {
  trace_id?: string | null;
  merged_trace_ids?: string[];
  capture_wait_ms?: number | null;
  speech_to_slice_ms?: number | null;
  audio_duration_ms?: number | null;
  asr_queue_ms?: number | null;
  asr_inference_ms?: number | null;
  asr_realtime_factor?: number | null;
  assembler_wait_ms?: number | null;
  translation_queue_ms?: number | null;
  translation_inference_ms?: number | null;
  delivery_ms?: number | null;
  end_to_end_ms?: number | null;
  first_speech_to_delivery_ms?: number | null;
  speech_end_to_final_delivery_ms?: number | null;
  frontend_receipt_to_render_ms?: number | null;
  frontend_render_confirmed_at?: number | null;
  asr_queue_audio_seconds?: number | null;
  asr_queue_oldest_wait_ms?: number | null;
  asr_queue_depth?: number | null;
}

export interface LatencyWindowSnapshot {
  sample_count: number;
  window_size: number;
  max_window_size: number;
  metrics: Record<string, { latest: number; p50: number; p95: number }>;
}

export interface TranslationStatus {
  is_running: boolean;
  url?: string;
}

export interface ServerInfo {
  public_port: number;
  public_server_running?: boolean;
  public_server_error?: string;
  enable_subtitle_sharing: boolean;
  lan_addresses: string[];
  tailscale?: { installed: boolean; running: boolean; dns_name: string; ips: string[] };
  allow_lan_admin?: boolean;
  lan_admin_active?: boolean;
  lan_admin_urls?: string[];
  lan_admin_password_set?: boolean;
}

export interface FfmpegCheckResult {
  available: boolean;
  path: string | null;
  version: string | null;
  checked_at: number;
}

export interface SystemCheckResponse {
  ffmpeg: FfmpegCheckResult;
}

export interface RuntimeGpuDevice {
  index: number;
  name: string;
  vendor: string;
  backend: string;
  memory_mb: number | null;
  is_integrated: boolean;
  arch_name?: string | null;
  is_supported_by_torch?: boolean | null;
  source: string;
}

export interface RuntimeCapabilities {
  profile: string;
  status: string;
  package_suffix: string;
  default_device_policy: string;
  allow_integrated_gpu: boolean;
  qwen3_default_dtype: string;
  qwen3_offline_models: string[];
  qwen3_asr_model_ids: string[];
  sensevoice_status: string;
  sensevoice_models: string[];
  sensevoice_model_ids: string[];
  sensevoice_note: string;
  parakeet_status: string;
  parakeet_models: string[];
  parakeet_model_ids: string[];
  parakeet_note: string;
  local_asr_engines: string[];
  remote_asr_engines: string[];
  asr_model_capabilities: AsrModelCapability[];
}

export interface AsrModelCapability {
  model_id: string;
  engine: string;
  language_mode: 'fixed' | 'limited' | 'multilingual';
  supported_languages: string[];
  default_language: string;
  note: string;
  supports_auto_language: boolean;
  supports_language_hint: boolean;
  supports_context: boolean;
  supported_sources: AudioSource[];
  streaming_behavior: 'vad_sliced';
}

export interface RuntimeSelection {
  kind: string;
  profile: string;
  policy: string;
  device: RuntimeGpuDevice | null;
  reason: string;
  ignored_devices: RuntimeGpuDevice[];
}

export interface RuntimeStatus {
  profile: string;
  status: string;
  package_suffix: string;
  device_policy: string;
  allow_integrated_gpu: boolean;
  profile_locked: boolean;
  packaged_profile: string | null;
  asr_compute_backend: 'auto' | 'gpu' | 'cpu';
  effective_asr_compute_backend: 'gpu' | 'cpu';
  capabilities: RuntimeCapabilities;
  asr_capabilities: RuntimeCapabilities;
  cpu_asr_runtime: {
    available: boolean;
    path: string;
    python: string;
    is_sidecar: boolean;
  };
  cpu: {
    name: string;
    logical_cores: number | null;
  };
  devices: RuntimeGpuDevice[];
  selection: RuntimeSelection;
}

export const configApi = {
  async getConfig(force = false): Promise<Config> {
    if (!force && cachedConfig) return cachedConfig;
    if (pendingConfigRequest) return pendingConfigRequest;

    pendingConfigRequest = axios.get(`${API_BASE}/config`).then((response) => {
      cachedConfig = response.data.data || response.data;
      return cachedConfig!;
    }).finally(() => {
      pendingConfigRequest = null;
    });
    return pendingConfigRequest;
  },

  async updateConfig(config: Config): Promise<Config> {
    // 使用 PUT 進行完整配置更新
    const response = await axios.put(`${API_BASE}/config`, config);
    cachedConfig = response.data.data || config;
    return cachedConfig!;
  },

  async updateSection(section: string, data: any): Promise<any> {
    // A stalled config write must not leave Settings in a permanent saving
    // state, especially after a large glossary or ASR bulk import.
    const response = await axios.patch(`${API_BASE}/config/${section}`, data, { timeout: 30_000 });
    const updatedSection = response.data.data ?? data;
    if (cachedConfig) cachedConfig = { ...cachedConfig, [section]: updatedSection };
    return updatedSection;
  },

  async resetConfig(): Promise<Config> {
    const response = await axios.post(`${API_BASE}/config/reset`);
    cachedConfig = response.data.data || response.data;
    return cachedConfig!;
  },

  async exportConfig(): Promise<void> {
    const response = await axios.get(`${API_BASE}/config/export`, {
      responseType: 'blob'
    });
    // 下載檔案
    const url = window.URL.createObjectURL(new Blob([response.data]));
    const link = document.createElement('a');
    link.href = url;
    link.setAttribute('download', 'config.yaml');
    document.body.appendChild(link);
    link.click();
    link.remove();
  },

  async importConfig(file: File): Promise<Config> {
    const formData = new FormData();
    formData.append('file', file);
    const response = await axios.post(`${API_BASE}/config/import/file`, formData, {
      headers: {
        'Content-Type': 'multipart/form-data'
      }
    });
    cachedConfig = response.data.data;
    return cachedConfig!;
  },

  applySnapshot(config: Config): Config {
    cachedConfig = config;
    return cachedConfig;
  },

  invalidateCache(): void {
    cachedConfig = null;
  },

  async getSessionPresets(): Promise<{ active_session_preset: string; presets: SessionPreset[] }> {
    const response = await axios.get(`${API_BASE}/config/session-presets`);
    return {
      active_session_preset: response.data?.active_session_preset || '',
      presets: Array.isArray(response.data?.presets) ? response.data.presets : [],
    };
  },

  async saveSessionPreset(payload: { name: string; description?: string; id?: string }): Promise<{ preset: SessionPreset; active_session_preset: string; presets: SessionPreset[] }> {
    const response = await axios.post(`${API_BASE}/config/session-presets`, payload);
    return {
      preset: response.data.preset,
      active_session_preset: response.data?.active_session_preset || '',
      presets: Array.isArray(response.data?.presets) ? response.data.presets : [],
    };
  },

  async deleteSessionPreset(presetId: string): Promise<{ active_session_preset: string; presets: SessionPreset[] }> {
    const response = await axios.delete(`${API_BASE}/config/session-presets/${encodeURIComponent(presetId)}`);
    return {
      active_session_preset: response.data?.active_session_preset || '',
      presets: Array.isArray(response.data?.presets) ? response.data.presets : [],
    };
  },

  async applySessionPreset(presetId: string): Promise<{ preset: SessionPreset; active_session_preset: string; config: Config }> {
    const response = await axios.post(`${API_BASE}/config/session-presets/${encodeURIComponent(presetId)}/apply`);
    const updated = response.data.config as Config;
    cachedConfig = updated;
    return {
      preset: response.data.preset,
      active_session_preset: response.data?.active_session_preset || presetId,
      config: updated,
    };
  }
};

export interface SessionPreset {
  id: string;
  name: string;
  description?: string;
  builtin: boolean;
  settings: {
    transcription?: { language?: string };
    translation?: {
      target_language?: string;
      provisional_translation_mode?: string;
      startup_audio_buffer_mode?: string;
      hy_mt2_style_text?: string;
      index_translate_style_text?: string;
    };
    terminology?: {
      use_terminology_glossary?: boolean;
      active_categories?: string[];
      contextual_disambiguation?: boolean;
    };
  };
}

export const serverApi = {
  async getInfo(): Promise<ServerInfo> {
    const response = await axios.get(`${API_BASE}/server/info`);
    return response.data;
  }
};

export const syncApi = {
  createEventSource(): EventSource {
    return new EventSource(`${API_BASE}/sync/events?client_id=${encodeURIComponent(getClientId())}`);
  }
};

export const systemApi = {
  async checkDependencies(): Promise<SystemCheckResponse> {
    const response = await axios.get(`${API_BASE}/system/check`);
    return response.data;
  }
};

export interface JaPunctAddonStatus {
  installed: boolean;
  repo_id: string;
  revision: string;
  size_bytes: number;
  state: 'idle' | 'downloading' | 'installing' | 'error';
  progress: number;
  error: string | null;
  path: string | null;
}

export interface CpuAsrBenchmarkResult {
  available: boolean;
  reason: string | null;
  threads?: number;
  logical_cores?: number;
  bench_median_ms?: number;
  predicted_2b_p95_ms?: number;
  predicted_nano_p95_ms?: number;
  ram_total_bytes?: number | null;
  ram_available_bytes?: number | null;
  recommended_model: 'CohereLabs/cohere-transcribe-2.0' | 'CohereLabs/cohere-transcribe-2.0-nano';
  explanation: string;
}

let refreshCpuBenchmark = false;
let cpuAsrBenchmarkRequest: Promise<CpuAsrBenchmarkResult> | undefined;
// An unavailable result is reused until invalidated (runtime installed), so a slow or missing
// runtime is not re-measured after every stop.
let cpuAsrBenchmarkUnavailable: CpuAsrBenchmarkResult | undefined;

export const runtimeApi = {
  invalidateCpuAsrBenchmark() {
    cpuAsrBenchmarkRequest = undefined;
    cpuAsrBenchmarkUnavailable = undefined;
    refreshCpuBenchmark = true;
  },
  benchmarkCpuAsr(): Promise<CpuAsrBenchmarkResult> {
    if (cpuAsrBenchmarkRequest) return cpuAsrBenchmarkRequest;
    if (cpuAsrBenchmarkUnavailable) return Promise.resolve(cpuAsrBenchmarkUnavailable);
    const request = axios.post<CpuAsrBenchmarkResult | { data: CpuAsrBenchmarkResult }>(
      `${API_BASE}/asr/cpu-benchmark`, undefined, {
        timeout: 25_000, params: refreshCpuBenchmark ? { refresh: 1 } : undefined,
      },
    ).then(({ data }) => 'data' in data ? data.data : data);
    cpuAsrBenchmarkRequest = request;
    const discard = () => {
      if (cpuAsrBenchmarkRequest === request) cpuAsrBenchmarkRequest = undefined;
    };
    void request.then(result => {
      if (cpuAsrBenchmarkRequest !== request) return;
      refreshCpuBenchmark = false;
      if (!result.available) {
        cpuAsrBenchmarkUnavailable = result;
        discard();
      }
    }, discard);
    return request;
  },
  async getJaPunctAddonStatus(): Promise<JaPunctAddonStatus> {
    const response = await axios.get(`${API_BASE}/runtime/ja-punct-addon`);
    return response.data.data;
  },
  async installJaPunctAddon(): Promise<JaPunctAddonStatus> {
    const response = await axios.post(`${API_BASE}/runtime/ja-punct-addon/install`);
    return response.data.data;
  },
  async deleteJaPunctAddon(): Promise<JaPunctAddonStatus> {
    const response = await axios.delete(`${API_BASE}/runtime/ja-punct-addon`);
    return response.data.data;
  },
  async getStatus(refresh = false): Promise<RuntimeStatus> {
    const response = await axios.get(`${API_BASE}/runtime/status${refresh ? '?refresh=true' : ''}`);
    return response.data.data || response.data;
  },
  async getCpuAsrSidecarStatus(): Promise<CpuAsrSidecarInstallStatus> {
    const response = await axios.get(`${API_BASE}/runtime/cpu-asr-sidecar`);
    return response.data.data || response.data;
  },
  async installCpuAsrSidecar(invalidateBenchmark = true): Promise<CpuAsrSidecarInstallStatus> {
    const response = await axios.post(`${API_BASE}/runtime/cpu-asr-sidecar/install`, {});
    const status = response.data.data || response.data;
    if (invalidateBenchmark && status.status === 'completed') runtimeApi.invalidateCpuAsrBenchmark();
    return status;
  },
  async cancelCpuAsrSidecarInstall(): Promise<CpuAsrSidecarInstallStatus> {
    const response = await axios.post(`${API_BASE}/runtime/cpu-asr-sidecar/cancel`, {});
    return response.data.data || response.data;
  },
  async importCpuAsrSidecar(archivePath: string): Promise<CpuAsrSidecarInstallStatus> {
    const response = await axios.post(`${API_BASE}/runtime/cpu-asr-sidecar/import`, { archive_path: archivePath });
    const status = response.data.data || response.data;
    if (status.status === 'completed') runtimeApi.invalidateCpuAsrBenchmark();
    return status;
  },
  async getDiagnostics(): Promise<Record<string, any>> {
    const response = await axios.get(`${API_BASE}/runtime/diagnostics`);
    return response.data.data || response.data;
  },
  async exportLogs(): Promise<{ blob: Blob; filename: string }> {
    const response = await axios.get(`${API_BASE}/runtime/logs/export`, { responseType: 'blob' });
    const filename = /filename="([^"]+)"/.exec(response.headers['content-disposition'] || '')?.[1]
      || `stream-translator-logs-${new Date().toISOString().replace(/[:.]/g, '-')}.zip`;
    return { blob: response.data, filename };
  },
  async getYtDlpStatus(): Promise<YtDlpStatus> {
    const response = await axios.get(`${API_BASE}/runtime/ytdlp`);
    return response.data.data;
  },
  async checkYtDlp(): Promise<YtDlpStatus> {
    const response = await axios.post(`${API_BASE}/runtime/ytdlp/check`, {});
    return response.data.data;
  },
  async updateYtDlp(): Promise<YtDlpStatus> {
    const response = await axios.post(`${API_BASE}/runtime/ytdlp/update`, {});
    return response.data.data;
  },
  async restoreYtDlp(): Promise<YtDlpStatus> {
    const response = await axios.post(`${API_BASE}/runtime/ytdlp/restore`, {});
    return response.data.data;
  },
  async getAppUpdateStatus(): Promise<AppUpdateStatus> {
    const response = await axios.get(`${API_BASE}/runtime/app-update`);
    return response.data.data || response.data;
  },
  async checkAppUpdate(): Promise<AppUpdateStatus> {
    const response = await axios.post(`${API_BASE}/runtime/app-update/check`, {});
    return response.data.data || response.data;
  },
  async downloadAppUpdate(): Promise<AppUpdateStatus> {
    const response = await axios.post(`${API_BASE}/runtime/app-update/download`, {});
    return response.data.data || response.data;
  },
  async cancelAppUpdate(): Promise<AppUpdateStatus> {
    const response = await axios.post(`${API_BASE}/runtime/app-update/cancel`, {});
    return response.data.data || response.data;
  },
  async prepareAppUpdateApply(): Promise<{ plan_path: string; updater_path: string }> {
    const response = await axios.post(`${API_BASE}/runtime/app-update/apply`, {});
    return response.data.data || response.data;
  }
};

export interface YtDlpStatus {
  bundled_version: string | null;
  active_version: string | null;
  latest_version: string | null;
  update_available: boolean;
  state: 'idle' | 'checking' | 'downloading' | 'installing' | 'error';
  progress: number;
  error: string | null;
}

export interface AppUpdateStatus {
  status: string;
  progress: number;
  message: string;
  error: string;
  current_version: string;
  latest_version: string;
  profile: string;
  available: boolean;
  asset_name: string;
  asset_url: string;
  asset_size: number;
  bytes_downloaded: number;
  bytes_total: number;
  release_url: string;
  release_notes: string;
  ready_to_apply: boolean;
  minimum_upgradable_version: string;
  requires_full_install: boolean;
  update_mode: 'app_only' | 'runtime_replace';
}

export interface CpuAsrSidecarInstallStatus {
  status: 'idle' | 'starting' | 'downloading' | 'verifying' | 'installing' | 'completed' | 'cancelled' | 'error';
  progress: number;
  message: string;
  error: string;
  bytes_downloaded: number;
  bytes_total: number;
  installed: boolean;
  healthy: boolean;
  health_error: string;
  engine_outdated?: boolean;
  restart_required: boolean;
  version: string;
  asset_name: string;
}

export type AudioSource = 'url' | 'file' | 'system_audio' | 'process_audio';

export function restoreAudioSource(source: unknown, fallback: AudioSource): AudioSource {
  if (source === 'microphone') return 'system_audio';
  if (source === 'url' || source === 'file' || source === 'system_audio' || source === 'process_audio') {
    return source;
  }
  return fallback;
}

export interface ProcessAudioTarget {
  window_handle: string;
  process_id: number;
  process_start_time: string;
  process_name: string;
  title: string;
}

export interface ProcessAudioTargetsResult {
  supported: boolean;
  message: string;
  targets: ProcessAudioTarget[];
}

export interface SourceCheckResult {
  source: AudioSource;
  status: 'ready' | 'error' | 'unknown';
  stage: string;
  message: string;
  recovery: string;
  trace_id: string;
  elapsed_ms: number;
  details: Record<string, any>;
}

export const readinessApi = {
  async get(): Promise<Record<string, any>> {
    const response = await axios.get(`${API_BASE}/readiness`);
    return response.data.data || response.data;
  },
  async getProcessAudioTargets(): Promise<ProcessAudioTargetsResult> {
    const response = await axios.get(`${API_BASE}/readiness/process-audio-targets`);
    return response.data.data || response.data;
  },
  async checkSource(payload: { source: AudioSource; value?: string; device_index?: number | null; process_id?: number; process_start_time?: string; window_handle?: string; duration_seconds?: number }): Promise<SourceCheckResult> {
    const response = await axios.post(`${API_BASE}/readiness/source-check`, payload);
    return response.data.data || response.data;
  },
};

export interface AudioDevice {
  index: number;
  name: string;
  sample_rate: number;
  is_default?: boolean;
}

export interface DeviceListResponse {
  success: boolean;
  devices: {
    microphones: AudioDevice[];
    system_audio: AudioDevice[];
  };
}

export interface StartTranslationRequest {
  audio_source?: AudioSource;
  process_id?: number;
  process_start_time?: string;
  window_handle?: string;
  process_name?: string;
  title?: string;
  url?: string;
  device_index?: number;
  model?: string;
  backend?: string;
  transcription_engine?: string;  // 轉錄引擎: qwen3-asr/sensevoice/parakeet-ctc-ja/openai-api/gemini-api
  qwen3_asr_model?: string;       // Qwen3-ASR 模型名稱
  sensevoice_model?: string;       // SenseVoice 模型名稱
  nemo_asr_model?: string;         // NVIDIA Parakeet / NeMo 模型名稱
  nemo_asr_dtype?: string;         // NVIDIA Parakeet dtype: bfloat16, float16, float32
  qwen3_flash_attention?: boolean;// Qwen3-ASR Flash Attention
  qwen3_dtype?: string;           // Qwen3-ASR 模型精度: bfloat16, float16, float32
  input_language?: string;  // 🔧 新增: Whisper 輸入語言
  target_language?: string;
  gpt_model?: string;
  translation_backend?: string;   // 翻譯後端: gpt/gemini/custom:ModelName
  translation_enabled?: boolean;  // 🔧 新增: 翻譯開關
  override_config?: any;
}

export interface StartResponse {
  success: boolean;
  task_id: string;
  sse_url: string;
  message: string;
  output_file_path?: string;
}

export type ModelEngine = 'qwen3-asr' | 'sensevoice' | 'parakeet-ctc-ja';
export type ModelComputeBackend = 'gpu' | 'cpu';

export interface StartModelDownloadRequest {
  engine: ModelEngine;
  model_id: string;
  compute_backend: ModelComputeBackend;
}

export interface ModelDownloadTask {
  task_id: string;
  engine: ModelEngine;
  model_id: string;
  compute_backend: ModelComputeBackend;
  status: 'pending' | 'downloading' | 'cancelling' | 'cancelled' | 'completed' | 'failed';
  progress: number;
  downloaded_bytes: number;
  total_bytes: number;
  message: string;
  error?: string | null;
  created_at: string;
  updated_at: string;
}

export interface DownloadedModelInfo {
  update_available?: boolean;
  engine: ModelEngine;
  model_id: string;
  repo_id: string;
  compute_backend: ModelComputeBackend;
  size_bytes: number;
  cache_path: string;
}

export interface LegacyModel {
  id: string;
  label: string;
  kind: 'hf' | 'sherpa' | 'archive' | 'retry';
  size_bytes: number | null;
  manual_only: boolean;
}

export interface LegacyDeleteResult {
  id: string;
  status: 'deleted' | 'not_found' | 'error';
  message?: string;
}

export interface ModelStorageInfo {
  storage_path: string;
  hub_cache_path: string;
  modelscope_cache_path?: string;
  sherpa_onnx_path: string;
  is_default: boolean;
}

type TaskStatusListener = (status: MessageEvent) => void;
const taskStatusListeners = new Map<string, TaskStatusListener>();
let startingTranslation = false;

export const translationApi = {
  async testGeminiAsr(model: string, key = ''): Promise<{ ok: boolean; message: string }> {
    const response = await axios.post(`${API_BASE}/asr/gemini-test`, { model, key }, { timeout: 20_000 });
    return response.data;
  },
  async testGemini(apiKey: string, model = 'gemini-2.5-flash-lite'): Promise<void> {
    await axios.post(`${API_BASE}/translation/test-gemini`, { api_key: apiKey, model });
  },
  async start(request: StartTranslationRequest, requireIdle = false): Promise<StartResponse> {
    if (startingTranslation) throw new Error('目前正在啟動轉譯任務，請稍候。');
    startingTranslation = true;
    try {
      if (requireIdle && (await this.getStatus()).tasks.some((task) => task.is_running)) {
        throw new Error('目前有進行中的轉譯任務，請先停止後再開始。');
      }
      const response = await axios.post(`${API_BASE}/translation/start`, request);
      return response.data;
    } finally {
      startingTranslation = false;
    }
  },

  observeTaskStatus(taskId: string, listener: TaskStatusListener): () => void {
    taskStatusListeners.set(taskId, listener);
    return () => taskStatusListeners.delete(taskId);
  },

  async getDevices(): Promise<DeviceListResponse> {
    const response = await axios.get(`${API_BASE}/translation/devices`);
    return response.data;
  },

  async stop(taskId?: string): Promise<void> {
    if (taskId) {
      await axios.delete(`${API_BASE}/translation/stop/${taskId}`);
    } else {
      // 停止所有任務
      const status = await this.getStatus();
      if (status.tasks && status.tasks.length > 0) {
        await Promise.all(status.tasks.map((t: any) =>
          axios.delete(`${API_BASE}/translation/stop/${t.task_id}`)
        ));
      }
    }
  },

  async getStatus(): Promise<{ success: boolean; active_tasks: number; tasks: any[] }> {
    const response = await axios.get(`${API_BASE}/translation/status`);
    return response.data;
  },

  createEventSource(taskId: string, since?: string): EventSource {
    const cursor = since && /^\d{1,20}$/.test(since) ? `?since=${since}` : '';
    const source = new EventSource(`${API_BASE}/translation/stream/${taskId}${cursor}`);
    source.addEventListener('status', event => taskStatusListeners.get(taskId)?.(event));
    return source;
  }
};

export const modelApi = {
  async getLegacyModels(): Promise<LegacyModel[]> {
    const response = await axios.get<{ models: LegacyModel[] }>(`${API_BASE}/models/legacy`);
    return response.data.models;
  },

  async deleteLegacyModels(ids: string[]): Promise<LegacyDeleteResult[]> {
    const response = await axios.post<{ results: LegacyDeleteResult[] }>(`${API_BASE}/models/legacy/delete`, { ids });
    return response.data.results;
  },

  async startDownload(request: StartModelDownloadRequest): Promise<{ success: boolean; task_id: string; message: string }> {
    const response = await axios.post(`${API_BASE}/models/download`, request);
    return response.data;
  },

  async getTasks(): Promise<{ success: boolean; tasks: ModelDownloadTask[] }> {
    const response = await axios.get(`${API_BASE}/models/tasks`);
    return response.data;
  },

  async getTask(taskId: string): Promise<ModelDownloadTask> {
    const response = await axios.get(`${API_BASE}/models/tasks/${taskId}`);
    return response.data;
  },

  async getDownloadedModels(): Promise<{ success: boolean; models: DownloadedModelInfo[] }> {
    const response = await axios.get(`${API_BASE}/models/list`);
    return response.data;
  },
  async cancelTask(taskId: string): Promise<ModelDownloadTask> {
    const response = await axios.post(`${API_BASE}/models/tasks/${taskId}/cancel`, {});
    return response.data;
  },

  async getStorage(): Promise<{ success: boolean; storage: ModelStorageInfo }> {
    const response = await axios.get(`${API_BASE}/models/storage`);
    return response.data;
  },
  async validateStorage(storagePath: string): Promise<{ success: boolean; path: string; recognized: string[] }> {
    const response = await axios.post(`${API_BASE}/models/storage/validate`, { storage_path: storagePath });
    return response.data;
  },

  async openStorage(): Promise<{ success: boolean; message: string }> {
    const response = await axios.post(`${API_BASE}/models/storage/open`);
    return response.data;
  },

  async deleteModel(engine: ModelEngine, modelId: string, computeBackend: ModelComputeBackend): Promise<{ success: boolean; message: string }> {
    const response = await axios.delete(`${API_BASE}/models/${engine}/${encodeURIComponent(modelId)}`, {
      params: { compute_backend: computeBackend },
    });
    return response.data;
  }
};

export interface AliasSuggestion {
  alias: string;
  canonical: string;
  count: number;
  best_score: number;
  reading_match: boolean | null;
  examples: string[];
  asr_engines: string[];
}
export interface AliasSuggestionsResponse {
  log_enabled: boolean;
  reading_enabled: boolean;
  updated_at: string | null;
  suggestions: AliasSuggestion[];
}
export interface ReadingAddonStatus {
  installed: boolean;
  version: string;
  size_bytes: number | null;
  state: 'idle' | 'downloading' | 'installing' | 'error';
  progress: number;
  error: string | null;
}
export const terminologyApi = {
  async getAliasSuggestions(): Promise<AliasSuggestionsResponse> {
    const response = await axios.get(`${API_BASE}/terminology/alias-suggestions`);
    return response.data;
  },
  async clearAliasSuggestions(): Promise<void> {
    await axios.delete(`${API_BASE}/terminology/alias-suggestions`);
  },
  async getReadingAddon(): Promise<ReadingAddonStatus> {
    const response = await axios.get(`${API_BASE}/terminology/reading-addon`);
    return response.data;
  },
  async installReadingAddon(): Promise<ReadingAddonStatus> {
    const response = await axios.post(`${API_BASE}/terminology/reading-addon/install`);
    return response.data;
  },
  async removeReadingAddon(): Promise<void> {
    await axios.delete(`${API_BASE}/terminology/reading-addon`);
  },
};
