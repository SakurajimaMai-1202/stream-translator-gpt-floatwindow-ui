<script setup lang="ts">
import axios from 'axios';
import { computed, onMounted, onUnmounted, ref } from 'vue';
import { useStatusSync } from '../composables/useStatusSync';
import { runtimeApi, type CpuAsrSidecarInstallStatus, type RuntimeStatus } from '../services/api';
import { llamaApi, type RuntimeInstallStatus, type RuntimeReleaseInfo } from '../services/llamaApi';
import { useLlamaStore } from '../stores/llama';
import { useTranslationStore } from '../stores/translation';

const llamaStore = useLlamaStore();
const translationStore = useTranslationStore();
const cpuStatus = ref<CpuAsrSidecarInstallStatus | null>(null);
const systemRuntime = ref<RuntimeStatus | null>(null);
const cpuWorking = ref(false);
const cpuError = ref('');
const offlineArchive = ref('');
const cpuBusy = computed(() => ['starting', 'downloading', 'verifying', 'installing'].includes(cpuStatus.value?.status || ''));
const cpuOnlineSupported = computed(() => ['cuda', 'rocm'].includes(systemRuntime.value?.profile || ''));
const cpuBadge = computed(() => {
  if (cpuBusy.value) return '安裝中';
  if (!cpuStatus.value) return cpuError.value ? '無法取得狀態' : '讀取中…';
  if (cpuStatus.value.healthy) return '已就緒';
  return cpuStatus.value.installed ? '需要修復' : '尚未安裝';
});
const cpuPath = computed(() => systemRuntime.value?.cpu_asr_runtime?.path || '');

const runtime = computed(() => llamaStore.serverStatus.runtime);
const release = ref<RuntimeReleaseInfo | null>(null);
const installStatus = ref<RuntimeInstallStatus | null>(null);
const installing = computed(() => ['resolving', 'downloading', 'verifying', 'staging', 'activating'].includes(installStatus.value?.state || ''));
const variantId = ref('');
const selectedVariant = computed(() => release.value?.variants.find(variant => variant.id === variantId.value));
const checkingRelease = ref(false);
const startingInstall = ref(false);
const releaseError = ref('');
const installError = ref('');
const installNotice = ref('');
const customPath = ref('');
const pathWorking = ref(false);
const pathError = ref('');
const pathNotice = ref('');
const llamaReady = ref(false);
const waitingForInstallStatus = ref(false);
const llamaLocked = computed(() =>
  !llamaReady.value || !installStatus.value || llamaStore.isServerRunning
  || installing.value || startingInstall.value || waitingForInstallStatus.value || pathWorking.value
);
let readingInstallStatus = false;
let completedJob: string | undefined;
let timer: number;

function errorMessage(error: unknown, fallback: string) {
  if (axios.isAxiosError(error)) {
    const detail = error.response?.data?.detail;
    if (typeof detail === 'string' && detail) return detail;
  }
  return fallback;
}

function percentage(progress: number) {
  return Math.round(Math.max(0, Math.min(1, progress)) * 100);
}

const cpuStages: Partial<Record<CpuAsrSidecarInstallStatus['status'], string>> = { starting: '準備下載', downloading: '下載中', verifying: '驗證中', installing: '套用中' };
const llamaStages = { idle: '待命', resolving: '解析版本', pending: '等待下載', downloading: '下載中', verifying: '驗證中', staging: '準備安裝', activating: '切換版本', completed: '安裝完成', error: '失敗' };

async function refreshCpuRuntime(refresh = false) {
  systemRuntime.value = await runtimeApi.getStatus(refresh);
  await translationStore.loadRuntimeStatus();
}

const cpuSync = useStatusSync('cpu_asr_sidecar.status', async () => {
  try {
    return { data: await runtimeApi.getCpuAsrSidecarStatus() };
  } catch (error) {
    cpuError.value = errorMessage(error, '無法重新整理 CPU 語音執行環境狀態。');
    throw error;
  }
}, async ({ data }) => {
  const previous = cpuStatus.value;
  cpuStatus.value = data;
  if (previous && previous.status !== 'completed' && data.status === 'completed') {
    runtimeApi.invalidateCpuAsrBenchmark();
    try {
      await refreshCpuRuntime(true);
    } catch (error) {
      cpuError.value = errorMessage(error, '無法重新整理 CPU 語音執行環境狀態。');
    }
  }
});

async function refreshCpu(includeSidecar = true) {
  if (cpuWorking.value) return;
  cpuWorking.value = true;
  cpuError.value = '';
  try {
    await Promise.all([includeSidecar ? cpuSync.refetch() : undefined, refreshCpuRuntime()]);
  } catch (error) {
    cpuError.value = errorMessage(error, '無法更新 CPU 語音執行環境狀態。');
  } finally {
    cpuWorking.value = false;
  }
}

async function changeCpu(
  operation: () => Promise<CpuAsrSidecarInstallStatus>,
  fallback: string,
) {
  if (cpuWorking.value) return;
  cpuWorking.value = true;
  cpuError.value = '';
  try {
    await operation();
    await cpuSync.refetch();
  } catch (error) {
    cpuError.value = errorMessage(error, fallback);
  } finally {
    cpuWorking.value = false;
  }
}

function importCpuSidecar() {
  const archive = offlineArchive.value.trim();
  if (!archive || cpuBusy.value) return;
  void changeCpu(() => runtimeApi.importCpuAsrSidecar(archive), '無法匯入離線套件。');
}

async function checkRelease() {
  if (checkingRelease.value) return;
  checkingRelease.value = true;
  releaseError.value = '';
  try {
    release.value = await llamaApi.getRuntimeReleases();
    const variants = release.value.variants;
    if (!variants.some(variant => variant.id === variantId.value && variant.installable)) {
      variantId.value = variants.find(variant => variant.recommended && variant.installable)?.id
        || variants.find(variant => variant.installable)?.id || '';
    }
  } catch (error) {
    releaseError.value = errorMessage(error, '無法取得 llama.cpp 官方版本資訊。');
  } finally {
    checkingRelease.value = false;
  }
}

async function refreshInstallStatus() {
  if (readingInstallStatus) return;
  readingInstallStatus = true;
  try {
    const status = await llamaApi.getRuntimeInstallStatus();
    installStatus.value = status;
    waitingForInstallStatus.value = false;
    installError.value = '';
    if (status.state === 'completed' && status.job_id !== completedJob) {
      const previous = runtime.value;
      await llamaStore.refreshServerStatus();
      if (previous?.path !== runtime.value?.path || previous?.version !== runtime.value?.version) {
        llamaStore.serverConfig.gpu_device = 'auto';
        llamaStore.serverConfig.gpu_device_name = '';
      }
      completedJob = status.job_id;
      installNotice.value = `llama.cpp ${status.tag} 已下載、驗證並安裝完成。`;
      await checkRelease();
    }
  } catch (error) {
    waitingForInstallStatus.value = true;
    installError.value = errorMessage(error, '無法更新 llama.cpp 安裝狀態，稍後會重試。');
  } finally {
    readingInstallStatus = false;
  }
}

async function installRuntime() {
  if (llamaLocked.value || !selectedVariant.value?.installable || release.value?.is_latest) return;
  if (!window.confirm('確定要下載並安裝所選的 llama.cpp 套件嗎？')) return;
  startingInstall.value = true;
  installNotice.value = '';
  installError.value = '';
  try {
    const result = await llamaApi.installRuntime(variantId.value);
    if (!result.success) {
      installError.value = result.message || '無法啟動 llama.cpp 安裝。';
      return;
    }
    waitingForInstallStatus.value = true;
    await refreshInstallStatus();
  } catch (error) {
    installError.value = errorMessage(error, '無法啟動 llama.cpp 安裝。');
  } finally {
    startingInstall.value = false;
  }
}

async function applyCustomPath() {
  if (llamaLocked.value) return;
  pathWorking.value = true;
  pathError.value = '';
  pathNotice.value = '';
  const config = llamaStore.serverConfig;
  const previous = { server_exe: config.server_exe, gpu_device: config.gpu_device, gpu_device_name: config.gpu_device_name };
  try {
    const value = customPath.value.trim();
    const validated = value ? await llamaApi.validateRuntime(value) : null;
    if (validated && (!validated.success || !validated.path)) {
      pathError.value = '無法驗證指定的 llama.cpp 執行檔。';
      return;
    }
    config.server_exe = validated?.path || '';
    if ((previous.server_exe || '') !== config.server_exe) {
      config.gpu_device = 'auto';
      config.gpu_device_name = '';
    }
    try {
      await llamaStore.saveConfig();
    } catch (error) {
      Object.assign(config, previous);
      throw error;
    }
    customPath.value = config.server_exe;
    pathNotice.value = validated ? `已驗證並套用自訂路徑。版本 ${validated.version}` : '已切回程式管理的 llama.cpp 執行環境。';
    await llamaStore.refreshServerStatus();
  } catch (error) {
    pathError.value = errorMessage(error, '無法驗證或儲存自訂路徑。');
  } finally {
    pathWorking.value = false;
  }
}

async function initializeLlama() {
  try {
    await llamaStore.initialize();
    customPath.value = llamaStore.serverConfig.server_exe || '';
    llamaReady.value = true;
    void checkRelease();
    await refreshInstallStatus();
  } catch (error) {
    installError.value = errorMessage(error, '無法讀取本地翻譯執行環境。');
  }
}

onMounted(() => {
  void refreshCpu(false);
  void initializeLlama();
  timer = window.setInterval(() => {
    if (installing.value || waitingForInstallStatus.value) void refreshInstallStatus();
  }, 2000);
});

onUnmounted(() => window.clearInterval(timer));
</script>

<template>
  <div class="fw-page commercial-page runtime-page min-w-0 break-words">
    <header>
      <h1 class="text-2xl font-bold">執行環境管理</h1>
      <p class="muted">集中管理 CPU 語音辨識與本地翻譯的執行環境、版本檢查與自訂路徑。</p>
    </header>

    <section class="runtime-card" aria-labelledby="cpu-runtime-heading">
      <div class="actions justify-between">
        <h2 id="cpu-runtime-heading">CPU 語音執行環境（sherpa-onnx Sidecar）</h2>
        <span class="badge" :class="{ ready: cpuStatus?.healthy && !cpuBusy, warning: cpuBusy || cpuStatus?.installed && !cpuStatus.healthy }">{{ cpuBadge }}</span>
      </div>

      <dl class="runtime-facts">
        <div v-if="cpuStatus?.installed"><dt>版本</dt><dd>{{ cpuStatus.version || '—' }}</dd></div>
        <div><dt>執行環境路徑</dt><dd>{{ cpuPath || '—' }}</dd></div>
      </dl>

      <div class="actions">
        <button class="primary" type="button" :disabled="!cpuOnlineSupported || !cpuStatus || cpuBusy || cpuWorking" @click="changeCpu(runtimeApi.installCpuAsrSidecar, '無法啟動 CPU 語音執行環境安裝。')">
          {{ cpuStatus?.installed ? (cpuStatus.healthy ? '重新安裝' : '修復安裝') : '下載並安裝' }}
        </button>
        <button v-if="cpuBusy" type="button" :disabled="cpuWorking || cpuStatus?.status === 'installing'" @click="changeCpu(runtimeApi.cancelCpuAsrSidecarInstall, '無法取消下載。')">取消下載</button>
        <button type="button" :disabled="cpuWorking" @click="refreshCpu()">重新整理</button>
      </div>
      <p v-if="systemRuntime && !cpuOnlineSupported" class="muted">線上安裝適用於 CUDA 或 ROCm 版本。</p>
      <div v-if="cpuStatus && cpuBusy">
        <progress :value="percentage(cpuStatus.progress)" max="100" aria-label="CPU 語音執行環境安裝進度"></progress>
        <p role="status">{{ cpuStages[cpuStatus.status] || '安裝中' }} · {{ percentage(cpuStatus.progress) }}%</p>
      </div>
      <p v-if="cpuStatus?.health_error && cpuStatus.installed && !cpuStatus.healthy && !cpuBusy" class="warning">健康檢查失敗：{{ cpuStatus.health_error }}</p>
      <p v-if="cpuError || cpuStatus?.status === 'error'" class="error" role="alert">{{ cpuError || cpuStatus?.error || '安裝失敗。' }}</p>
      <p v-if="cpuStatus?.status === 'cancelled'" class="muted" role="status">已取消下載。</p>
      <p v-if="cpuStatus?.restart_required" class="warning" role="status">請重新啟動應用程式以套用變更。</p>

      <form class="runtime-form" @submit.prevent="importCpuSidecar">
        <label for="cpu-offline-archive">離線套件路徑</label>
        <div class="input-actions">
          <input id="cpu-offline-archive" v-model="offlineArchive" type="text" placeholder="例如 D:\下載\CPU-ASR-Sidecar.zip" :disabled="cpuBusy || cpuWorking" />
          <button type="submit" :disabled="cpuBusy || cpuWorking || !offlineArchive.trim()">匯入離線套件</button>
        </div>
      </form>
    </section>

    <section class="runtime-card" aria-labelledby="llama-runtime-heading">
      <div class="actions justify-between">
        <h2 id="llama-runtime-heading">本地翻譯執行環境（llama.cpp）</h2>
        <span class="badge" :class="{ ready: runtime?.installed }">{{ !llamaReady ? '讀取中…' : runtime?.installed ? '已安裝' : '尚未安裝' }}</span>
      </div>

      <dl class="runtime-facts">
        <div><dt>版本、建置與提交資訊</dt><dd class="version-info">{{ runtime?.version || '—' }}</dd></div>
        <div><dt>目前使用的執行檔</dt><dd>{{ runtime?.path || '—' }}</dd></div>
        <div v-if="runtime?.installed"><dt>執行環境來源</dt><dd>{{ runtime.source === 'custom' ? '自訂路徑' : '程式管理' }}</dd></div>
      </dl>

      <div class="actions">
        <button type="button" :disabled="checkingRelease" @click="checkRelease">{{ checkingRelease ? '檢查中…' : '檢查更新' }}</button>
        <a :href="runtime?.download_url || 'https://github.com/ggml-org/llama.cpp/releases/latest'" target="_blank" rel="noopener noreferrer">查看官方發布頁 ↗</a>
      </div>
      <p v-if="releaseError" class="error" role="alert">{{ releaseError }}</p>

      <template v-if="release">
        <div class="actions muted">
          <span>官方最新版 {{ release.tag }}</span>
          <span v-if="release.installed_tag">已安裝套件 {{ release.installed_tag }} {{ release.installed_variant }}</span>
        </div>
        <p v-if="release.is_latest" class="ready" role="status">已安裝官方最新版本。</p>
        <p v-if="release.detected_gpus?.length" class="muted">偵測到的顯卡：{{ release.detected_gpus.map(gpu => gpu.name).join('、') }}</p>
        <p v-if="release.recommendation_reason" class="muted">{{ release.recommendation_reason }}</p>
        <fieldset v-if="release.variants.length" class="variants" :disabled="installing || startingInstall">
          <legend>安裝套件</legend>
          <label v-for="variant in release.variants" :key="variant.id" class="variant">
            <input v-model="variantId" type="radio" name="llama-runtime-variant" :value="variant.id" :disabled="!variant.installable" />
            <span class="min-w-0">
              <strong>{{ variant.label }}</strong>
              <span v-if="variant.recommended" class="badge">依硬體推薦</span>
              <span v-if="variant.installed_latest" class="badge ready">已安裝最新版</span>
              <small class="block muted">{{ Math.round(variant.size / 1024 / 1024) }} MB · {{ variant.assets.length }} 個官方檔案<template v-if="variant.runtime_version"> · {{ variant.backend === 'hip' ? 'ROCm' : variant.backend.toUpperCase() }} {{ variant.runtime_version }}</template></small>
              <small v-for="asset in variant.assets" :key="asset.name" class="block muted">{{ asset.name }}</small>
              <small v-if="variant.compatibility_error" class="warning">{{ variant.compatibility_error }}</small>
            </span>
          </label>
        </fieldset>
        <div v-if="!release.is_latest" class="actions">
          <button type="button" class="primary" :disabled="llamaLocked || checkingRelease || !!releaseError || !selectedVariant?.installable" @click="installRuntime">
            {{ installing || startingInstall ? '下載安裝中…' : release.installed_tag || runtime?.installed ? '更新至最新版本' : '下載並安裝' }}
          </button>
        </div>
      </template>

      <div v-if="installStatus && installStatus.state !== 'idle'" class="install-progress">
        <progress v-if="installing" :value="percentage(installStatus.progress)" max="100" aria-label="llama.cpp 安裝進度"></progress>
        <p role="status">{{ llamaStages[installStatus.state] }}<template v-if="installing"> · {{ percentage(installStatus.progress) }}%</template></p>
        <div v-for="file in installStatus.files" :key="file.name">
          <small class="block muted">{{ file.name }} · {{ llamaStages[file.state] }} · {{ percentage(file.progress) }}%</small>
          <progress v-if="installing" :value="percentage(file.progress)" max="100" :aria-label="file.name + ' 下載進度'"></progress>
          <small v-if="file.error" class="error">{{ file.error }}</small>
        </div>
        <p v-if="installStatus.fallback_reason" class="warning">{{ installStatus.fallback_reason }}</p>
        <p v-if="installStatus.error" class="error" role="alert">{{ installStatus.error }}</p>
      </div>
      <p v-if="installError" class="error" role="alert">{{ installError }}</p>
      <p v-if="installNotice" class="ready" role="status">{{ installNotice }}</p>
      <p v-if="llamaStore.isServerRunning" class="warning">請先停止 llama.cpp 伺服器，再更換執行環境。</p>

      <form class="runtime-form" @submit.prevent="applyCustomPath">
        <label for="custom-llama-runtime">自訂 Runtime 資料夾或 llama-server.exe（留空使用程式管理版本）</label>
        <div class="input-actions">
          <input id="custom-llama-runtime" v-model="customPath" type="text" placeholder="例如 D:\llama.cpp" :disabled="llamaLocked" />
          <button type="submit" :disabled="llamaLocked">{{ pathWorking ? '驗證中…' : '驗證並套用' }}</button>
        </div>
        <p v-if="pathError" class="error" role="alert">{{ pathError }}</p>
        <p v-if="pathNotice" class="ready" role="status">{{ pathNotice }}</p>
      </form>
    </section>
  </div>
</template>

<style scoped>
.runtime-page { display: grid; gap: 1rem; align-content: start; }
.runtime-page header > p { margin-top: .35rem; }
.runtime-card {
  display: grid;
  min-width: 0;
  gap: .85rem;
  padding: clamp(1rem, 3vw, 1.5rem);
  border: 1px solid var(--fw-border, #ffffff22);
  border-radius: 1rem;
  background: var(--fw-surface, #111b2bcb);
  overflow-wrap: anywhere;
}
.runtime-card h2 { min-width: 0; font-size: 1.125rem; font-weight: 650; }
.actions { display: flex; min-width: 0; flex-wrap: wrap; align-items: center; gap: .65rem; }
.runtime-card button, .input-actions input {
  min-width: 0;
  max-width: 100%;
  padding: .55rem .8rem;
  border: 1px solid var(--fw-border, #ffffff22);
  border-radius: .55rem;
  background: #ffffff0d;
}
.runtime-card button:hover:not(:disabled) { background: #ffffff20; }
.runtime-card button.primary { background: #164e63; border-color: #2282a0; }
.runtime-card button:disabled { opacity: .45; cursor: not-allowed; }
.runtime-card a { color: #a5d8ff; text-decoration: underline; text-underline-offset: .2em; }
.badge { display: inline-block; border-radius: 999px; padding: .15rem .6rem; font-size: .8rem; background: #ffffff12; }
.variant .badge { margin: .15rem .3rem; }
.muted, dt { color: var(--fw-text-secondary, #b4c0d0); }
.ready { color: #9bddb9; }
.warning { color: #f3cf8c; }
.error { color: #f4b6bb; }
.runtime-facts { display: grid; gap: .65rem; font-size: .875rem; }
.runtime-facts > div { min-width: 0; }
.runtime-facts dd { margin: .15rem 0 0; }
.version-info { white-space: pre-wrap; }
.runtime-form { display: grid; gap: .55rem; padding-top: .85rem; border-top: 1px solid var(--fw-border, #ffffff22); }
.input-actions { display: flex; flex-wrap: wrap; gap: .55rem; min-width: 0; }
.input-actions input { flex: 1 1 18rem; width: 100%; }
.variants { min-width: 0; display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 16rem), 1fr)); gap: .55rem; }
.variants legend { margin-bottom: .4rem; }
.variant { display: flex; align-items: start; gap: .55rem; padding: .7rem; border: 1px solid var(--fw-border, #ffffff22); border-radius: .55rem; }
.variant:has(input:checked) { border-color: #5bc0df; background: #1d526533; }
.variant input { margin-top: .25rem; }
.install-progress { display: grid; min-width: 0; gap: .4rem; }
progress { display: block; width: 100%; height: .65rem; accent-color: #5bc0df; }
</style>
