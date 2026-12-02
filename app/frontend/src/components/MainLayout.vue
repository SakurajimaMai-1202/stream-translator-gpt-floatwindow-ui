<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue';
import { useInterfaceModeStore } from '../stores/interfaceMode';
import { useRouter, useRoute } from 'vue-router';
import { useNativePicker } from '../composables/useNativePicker';
import BrandIcon from './BrandIcon.vue';
import AppIcon from './AppIcon.vue';
import UiSelect from './UiSelect.vue';

import { useLlamaStore } from '../stores/llama';
import { useTranslationStore } from '../stores/translation';
import { acquireSyncEventSource, releaseSyncEventSource } from '../composables/sharedSyncSource';
import { runtimeApi } from '../services/api';

const { available, pickFolder, pickFile } = useNativePicker();
type ResourcePathField = 'existingAsrStoragePath' | 'existingLlamaServerExe' | 'existingLlamaModelPath' | 'offlineCpuAsrArchive';
async function browseResource(field: ResourcePathField, title: string, filter?: string) {
  if (interfaceMode.busy) return;
  const path = filter
    ? await pickFile(title, filter)
    : await pickFolder(title, interfaceMode[field]);
  if (path) interfaceMode[field] = path;
}
const llamaStore = useLlamaStore();
const translationStore = useTranslationStore();
// Include this client's saves too: the page-level sync helper filters them out. Only the
// banner's server-side copy is updated, never the config being edited on Home.
let configSyncSource: EventSource | null = null;
const configEvents = ['config.updated', 'config.reset', 'config.imported'];
const refreshSessionConfig = (event?: Event) => {
  let snapshot = null;
  if (event && 'data' in event) {
    try { snapshot = JSON.parse((event as MessageEvent).data)?.config || null; }
    catch { /* Fetch quietly if the event cannot provide a snapshot. */ }
  }
  void translationStore.refreshSessionServerConfig(snapshot);
};
onMounted(() => {
  configSyncSource = acquireSyncEventSource();
  configEvents.forEach(name => configSyncSource!.addEventListener(name, refreshSessionConfig));
  refreshSessionConfig();
});
onUnmounted(() => {
  configEvents.forEach(name => configSyncSource?.removeEventListener(name, refreshSessionConfig));
  if (configSyncSource) releaseSyncEventSource();
});
const dismissedRuntime = ref(false);
const dismissedSession = ref(false);
const restarting = ref(false);
const restartError = ref('');
watch(() => [llamaStore.runtimeFingerprint, llamaStore.appliedRuntimeFingerprint], () => {
  dismissedRuntime.value = false;
});
watch(() => [translationStore.sessionFingerprint, translationStore.appliedSessionSnapshot], () => {
  dismissedSession.value = false;
});
const showRuntimeNotice = computed(() => llamaStore.hasPendingRuntimeChanges
  && !dismissedRuntime.value && route.path !== '/local-translation');
const showSessionNotice = computed(() => translationStore.hasPendingSessionChanges && !dismissedSession.value);
async function restartLocalModel() {
  restarting.value = true;
  restartError.value = '';
  try { await llamaStore.applyAndRestart(); }
  catch (error: any) { restartError.value = llamaStore.errorMessage || error?.message || '重新啟動失敗'; }
  finally { restarting.value = false; }
}

const router = useRouter();
const route = useRoute();
const interfaceMode = useInterfaceModeStore();
onMounted(() => { void interfaceMode.load(); });
watch(() => interfaceMode.mode, (mode) => {
  if (mode === 'simple' && (
    (route.path === '/settings' && !['general', 'translation'].includes(String(route.query.tab || 'general')))
  )) void router.replace('/');
});
const visibleSettingsGroups = computed(() => interfaceMode.isSimple
  ? [{ groupName: '常用設定', items: [{ id: 'general', name: '一般設定' }, { id: 'translation', name: '翻譯選項' }, { id: 'local-translation', path: '/local-translation', name: '本地翻譯', icon: 'llm-models' }] }]
  : settingsGroups);
// Packaged builds bake VITE_APP_VERSION in; the running backend is the authoritative
// source (backend/config.py APP_VERSION), so a dev build never shows a stale number.
const appVersion = ref<string>(import.meta.env.VITE_APP_VERSION || '');
onMounted(async () => {
  try {
    const status = await runtimeApi.getAppUpdateStatus();
    if (status?.current_version) appVersion.value = status.current_version;
  } catch { /* Keep the build-time version when the backend is unreachable. */ }
});
const isMobileMenuOpen = ref(false);

// Define navigation items
const primaryNavigation = [
  { path: '/', name: '即時轉譯', id: 'home' },
  { path: '/subtitle-style', name: '字幕外觀', id: 'subtitle-style' },
  { path: '/guide', name: '使用教學', id: 'guide' }
];

type SettingsNavItem = { id: string; name: string; path?: string; icon?: string };
const settingsGroups: Array<{ groupName: string; items: SettingsNavItem[] }> = [
  {
    groupName: '系統與輸入',
    items: [
      { id: 'general', name: '一般設定' },
      { id: 'input', name: '輸入選項' },
      { id: 'output', name: '輸出與通知' },
      { id: 'diagnostics', name: '進階設定／疑難排解' }
    ]
  },
  {
    groupName: '語音辨識與切片',
    items: [
      { id: 'audio_vad', name: '音訊切片/VAD' },
      { id: 'transcription', name: '轉錄選項' },
      { id: 'model_management', name: 'ASR模型管理' }
    ]
  },
  {
    groupName: '翻譯與術語',
    items: [
      { id: 'translation', name: '翻譯選項' },
      { id: 'local-translation', path: '/local-translation', name: '本地翻譯', icon: 'llm-models' },
      { id: 'terminology', name: '術語表' }
    ]
  }
];

// Check active status
function isTabActive(tabId: string) {
  if (tabId === 'local-translation') return route.path === '/local-translation';
  if (route.path === '/settings') {
    return (route.query.tab || 'general') === tabId;
  }
  return false;
}

function navigateTo(path: string, tabId?: string) {
  isMobileMenuOpen.value = false;
  if (tabId) {
    if (route.path === '/settings' && route.query.tab === tabId) return;
    router.replace({ path: '/settings', query: { tab: tabId } });
  } else {
    if (route.path === path) return;
    router.push(path);
  }
}

watch(() => route.fullPath, () => {
  isMobileMenuOpen.value = false;
});
</script>

<template>
  <div v-if="!interfaceMode.loaded || !interfaceMode.mode || interfaceMode.pendingMode" class="fw-onboarding flex h-screen overflow-y-auto bg-slate-950 p-6 text-white">
    <!-- body has overflow hidden; m-auto centres the card when it fits and lets it scroll when it does not. -->
    <section v-if="!interfaceMode.loaded" class="m-auto w-full max-w-2xl space-y-6 text-center">
      <p v-if="!interfaceMode.error" role="status">正在讀取設定…</p>
      <p v-if="interfaceMode.error" role="alert" class="text-red-300">{{ interfaceMode.error }}</p>
      <button v-if="interfaceMode.error && !interfaceMode.busy" class="rounded-lg border px-4 py-2" @click="interfaceMode.load()">重新讀取</button>
    </section>
    <section v-else class="m-auto w-full max-w-2xl space-y-6" aria-labelledby="interface-mode-title">
      <template v-if="interfaceMode.onboardingStep === 'mode'">
      <h1 id="interface-mode-title" class="text-2xl font-bold">第一次使用，選擇操作方式</h1>
      <p class="text-sm text-slate-300">簡單模式會自動準備語音辨識與翻譯；選擇會記住，之後可在側欄切換。</p>
      <p v-if="interfaceMode.localJobBusy" class="text-sm text-amber-200">下載或設定進行中，完成後才能切換模式。</p>
      <div v-if="interfaceMode.loaded" class="grid gap-4 sm:grid-cols-2">
        <button :disabled="interfaceMode.busy || interfaceMode.localJobBusy" class="rounded-2xl border border-indigo-400 bg-indigo-500/15 p-6 text-left disabled:opacity-50" @click="interfaceMode.select('simple')">
          <span class="block text-lg font-bold">簡單模式 · 推薦</span>
          <span class="mt-3 block text-sm text-slate-300">選擇音訊來源與語言，開始翻譯。保留日常操作與字幕控制。</span>
        </button>
        <button :disabled="interfaceMode.busy || interfaceMode.localJobBusy" class="rounded-2xl border border-slate-600 bg-slate-900 p-6 text-left disabled:opacity-50" @click="interfaceMode.select('advanced')">
          <span class="block text-lg font-bold">進階模式</span>
          <span class="mt-3 block text-sm text-slate-300">完整設定、辨識引擎、模型管理、音訊切片、執行日誌與分享。</span>
        </button>
      </div>
      <p class="text-sm leading-6 text-slate-400">
        如果下載 Runtime 或模型速度太慢，可以先到
        <a href="https://one.one.one.one/" target="_blank" rel="noopener noreferrer" class="font-semibold text-indigo-300 underline hover:text-indigo-200">Cloudflare 官方網站下載 WARP ↗</a>，
        在 Cloudflare One Client 選擇「流量和 DNS」模式並按「連線」，連上後回到程式重新下載。實際速度依網路環境而異。
      </p>
      <div v-if="interfaceMode.loaded" class="flex flex-col gap-2 sm:flex-row">
        <button :disabled="interfaceMode.busy" class="rounded-lg border border-cyan-400/40 bg-cyan-500/10 px-4 py-2 text-sm font-semibold text-cyan-100 disabled:opacity-50" @click="interfaceMode.openExistingResources()">使用本機已有檔案</button>
        <button :disabled="interfaceMode.busy" class="rounded-lg border border-white/15 bg-white/5 px-4 py-2 text-sm text-slate-200 disabled:opacity-50" @click="interfaceMode.skipSetup()">稍後設定，先進入程式</button>
      </div>
      </template>
      <template v-else-if="interfaceMode.onboardingStep === 'purpose'">
        <div>
          <p class="text-sm font-bold uppercase tracking-widest text-indigo-300">步驟 1／3</p>
          <h1 id="interface-mode-title" class="mt-2 text-2xl font-bold">先完成一種用途</h1>
          <p class="mt-2 text-base text-slate-300">選擇你現在要使用的來源與語言；只會準備這次需要的一個辨識模型。</p>
        </div>
        <fieldset class="space-y-3 rounded-2xl border border-white/10 bg-white/5 p-5">
          <legend class="px-2 text-base font-bold">聲音從哪裡來？</legend>
          <div class="grid gap-3 sm:grid-cols-2">
            <label v-for="item in [
              { value: 'system_audio', label: '電腦播放的聲音' },
              { value: 'process_audio', label: '指定應用程式音訊' },
              { value: 'microphone', label: '麥克風' },
              { value: 'file', label: '影音檔案' },
              { value: 'url', label: '直播網址' },
            ]" :key="item.value" class="flex cursor-pointer items-center gap-3 rounded-xl border border-white/15 p-3 text-base">
              <input v-model="interfaceMode.selectedSource" type="radio" :value="item.value" class="h-4 w-4 accent-indigo-500" />
              {{ item.label }}
            </label>
          </div>
        </fieldset>
        <label class="block rounded-2xl border border-white/10 bg-white/5 p-5 text-base font-bold">輸入語言
          <select v-model="interfaceMode.selectedLanguage" class="mt-3 w-full rounded-xl border border-white/20 bg-slate-950 px-4 py-3 text-base text-white">
            <option value="ja">日文</option>
            <option value="zh">中文</option>
            <option value="en">英文</option>
            <option value="ko" disabled>韓文（請使用進階模式選擇支援模型）</option>
          </select>
          <span class="mt-3 block text-sm font-normal text-slate-300">
            將準備：{{ interfaceMode.selectedStarterModel?.label || '目前沒有簡單模式相容模型' }}；下載大小未知時會明示未知。
          </span>
        </label>
        <div class="flex flex-wrap gap-3">
          <button :disabled="interfaceMode.busy || !interfaceMode.selectedStarterModel" class="rounded-lg bg-indigo-500 px-5 py-3 text-base font-bold disabled:opacity-45" @click="interfaceMode.continueFromPurpose()">繼續選擇翻譯方式</button>
          <button class="rounded-lg border border-white/20 px-4 py-3 text-base" @click="interfaceMode.backToModeChoice()">返回</button>
        </div>
      </template>
      <template v-else-if="interfaceMode.onboardingStep === 'translation'">
        <div>
          <p class="text-sm font-bold uppercase tracking-widest text-indigo-300">步驟 2／3 · 翻譯方式</p>
          <h1 id="interface-mode-title" class="mt-2 text-2xl font-bold">你想如何顯示字幕？</h1>
          <p class="mt-2 text-base text-slate-300">可選本機翻譯、Gemini 雲端翻譯，或只顯示語音辨識的原文。</p>
        </div>
        <div v-if="interfaceMode.hardware?.selected_gpu" class="rounded-xl border border-white/10 bg-white/5 p-4 text-sm">
          偵測到 {{ interfaceMode.hardware.selected_gpu.name }} · {{ interfaceMode.hardware.vram_gb }} GB VRAM
          <span class="ml-2 rounded-full bg-indigo-400/15 px-2 py-1 text-xs text-indigo-200">{{ interfaceMode.hardware.vram_tier_label }}</span>
        </div>
        <p v-if="!interfaceMode.hardware" class="rounded-xl border border-amber-400/20 bg-amber-500/10 p-4 text-sm text-amber-200">
          無法偵測本機翻譯所需的硬體資訊，仍可選擇 Gemini 雲端翻譯或只顯示原文。
        </p>
        <div class="grid gap-4 md:grid-cols-3">
          <fieldset :disabled="interfaceMode.busy || !interfaceMode.hardware?.simple_setup.supported" class="min-w-0 rounded-2xl border border-emerald-400/40 bg-emerald-500/10 p-5 text-left disabled:opacity-45" aria-labelledby="local-translation-title">
            <h2 id="local-translation-title" class="text-lg font-bold">使用這台電腦翻譯</h2>
            <label v-for="option in interfaceMode.hardware?.simple_setup.options ?? []" :key="option.key" class="mt-3 flex items-start gap-2 text-sm">
              <input v-model="interfaceMode.selectedLocalOptionKey" type="radio" name="onboarding-local-model" :value="option.key" class="mt-1" />
              <span>{{ option.name }} · {{ option.quant }} · 約 {{ option.size_gb }} GB
                <span v-if="option.recommended" class="ml-1 rounded bg-emerald-400/15 px-1.5 py-0.5 text-xs text-emerald-200">推薦</span>
                <small class="mt-1 block text-slate-300">{{ option.note }}</small>
              </span>
            </label>
            <p class="mt-3 text-xs text-emerald-200">{{ interfaceMode.hardware?.simple_setup.reason }}</p>
            <p class="mt-3 text-xs leading-5 text-slate-300">下載完成後進入首頁，打開『本地 LLM 翻譯』開關即可啟動；之後可在「本地翻譯」頁更換模型。</p>
            <button :disabled="interfaceMode.busy || !interfaceMode.hardware?.simple_setup.supported || !interfaceMode.selectedLocalOption" class="mt-3 w-full rounded-lg bg-emerald-600 px-4 py-2 text-sm font-bold disabled:opacity-45" @click="interfaceMode.configureLocal()">下載並設定</button>
          </fieldset>
          <div class="rounded-2xl border border-indigo-400/40 bg-indigo-500/10 p-5">
            <span class="block text-lg font-bold">使用 Gemini 雲端翻譯</span>
            <span class="mt-2 block text-sm text-slate-300">不下載翻譯模型，需要網路與 Google API Key。</span>
            <a href="https://aistudio.google.com/api-keys" target="_blank" rel="noopener noreferrer" class="mt-3 inline-block text-sm font-semibold text-indigo-300 underline">前往 Google AI Studio 取得 API Key ↗</a>
            <input v-model="interfaceMode.googleApiKey" type="password" autocomplete="off" placeholder="貼上 API Key" class="mt-3 w-full rounded-lg border border-white/20 bg-slate-950 px-3 py-2 text-sm text-white" />
            <button :disabled="interfaceMode.busy || !interfaceMode.googleApiKey.trim()" class="mt-3 w-full rounded-lg bg-indigo-500 px-4 py-2 text-sm font-bold disabled:opacity-45" @click="interfaceMode.configureCloud()">測試並繼續</button>
            <p class="mt-2 text-xs text-white/45">預設模型：gemini-2.5-flash-lite</p>
          </div>
          <div class="rounded-2xl border border-cyan-400/40 bg-cyan-500/10 p-5">
            <h2 class="text-lg font-bold">只顯示原文（不翻譯，免 API Key）</h2>
            <p class="mt-2 text-sm text-slate-300">使用這台電腦辨識語音並產生原文字幕。</p>
            <button :disabled="interfaceMode.busy" class="mt-3 w-full rounded-lg bg-cyan-700 px-4 py-2 text-sm font-bold disabled:opacity-45" @click="interfaceMode.configureTranscriptOnly()">繼續設定</button>
          </div>
        </div>
        <button class="text-sm text-slate-300 underline" @click="interfaceMode.backToModeChoice()">返回選擇介面</button>
      </template>
      <template v-else-if="interfaceMode.onboardingStep === 'local'">
        <div>
          <p class="text-xs font-bold uppercase tracking-widest text-cyan-300">離線／手動設定</p>
          <h1 id="interface-mode-title" class="mt-2 text-2xl font-bold">使用本機已有資源</h1>
          <p class="mt-2 text-sm text-slate-300">只填你已有的項目。儲存後會進入進階模式，不會自動下載。</p>
        </div>
        <div class="space-y-4 rounded-2xl border border-white/10 bg-white/5 p-5">
          <label class="block text-sm text-slate-200">ASR 模型根目錄
            <div class="mt-2 flex gap-2">
              <input v-model="interfaceMode.existingAsrStoragePath" type="text" placeholder="例如 D:\\StreamTranslatorModels" class="min-w-0 flex-1 rounded-lg border border-white/20 bg-slate-950 px-3 py-2 text-white" />
              <button v-if="available" type="button" :disabled="interfaceMode.busy" class="shrink-0 rounded-lg border border-white/20 px-3 py-2 text-sm disabled:opacity-50" @click="browseResource('existingAsrStoragePath', '選擇 ASR 模型根目錄')">瀏覽…</button>
            </div>
          </label>
          <label class="block text-sm text-slate-200">llama.cpp Runtime 資料夾
            <div class="mt-2 flex gap-2">
              <input v-model="interfaceMode.existingLlamaServerExe" type="text" placeholder="例如 D:\\llama.cpp" class="min-w-0 flex-1 rounded-lg border border-white/20 bg-slate-950 px-3 py-2 text-white" />
              <button v-if="available" type="button" :disabled="interfaceMode.busy" class="shrink-0 rounded-lg border border-white/20 px-3 py-2 text-sm disabled:opacity-50" @click="browseResource('existingLlamaServerExe', '選擇 llama.cpp Runtime 資料夾')">瀏覽…</button>
            </div>
          </label>
          <p class="text-xs text-slate-400">填入包含 llama-server.exe 的資料夾，驗證時會自動偵測。</p>
          <label class="block text-sm text-slate-200">GGUF 翻譯模型
            <div class="mt-2 flex gap-2">
              <input v-model="interfaceMode.existingLlamaModelPath" type="text" placeholder="例如 D:\\Models\\Hy-MT2.gguf" class="min-w-0 flex-1 rounded-lg border border-white/20 bg-slate-950 px-3 py-2 text-white" />
              <button v-if="available" type="button" :disabled="interfaceMode.busy" class="shrink-0 rounded-lg border border-white/20 px-3 py-2 text-sm disabled:opacity-50" @click="browseResource('existingLlamaModelPath', '選擇 GGUF 翻譯模型', 'GGUF 模型 (*.gguf);;所有檔案 (*.*)')">瀏覽…</button>
            </div>
          </label>
          <label class="block text-sm text-slate-200">CPU ASR Runtime 離線 ZIP（選填）
            <div class="mt-2 flex gap-2">
              <input v-model="interfaceMode.offlineCpuAsrArchive" type="text" placeholder="例如 D:\\Downloads\\StreamTranslator-CPU-ASR-Sidecar.zip" class="min-w-0 flex-1 rounded-lg border border-white/20 bg-slate-950 px-3 py-2 text-white" />
              <button v-if="available" type="button" :disabled="interfaceMode.busy" class="shrink-0 rounded-lg border border-white/20 px-3 py-2 text-sm disabled:opacity-50" @click="browseResource('offlineCpuAsrArchive', '選擇 CPU ASR Runtime 離線 ZIP', 'ZIP 壓縮檔 (*.zip);;所有檔案 (*.*)')">瀏覽…</button>
            </div>
          </label>
          <p class="text-xs leading-5 text-slate-400">ASR 根目錄應包含 hub、modelscope 或 sherpa-onnx 子目錄；變更位置不會搬移或刪除既有檔案。</p>
        </div>
        <div class="flex flex-wrap gap-3">
          <button :disabled="interfaceMode.busy" class="rounded-lg bg-cyan-600 px-4 py-2 font-bold disabled:opacity-50" @click="interfaceMode.configureExistingResources()">驗證並儲存</button>
          <button :disabled="interfaceMode.busy" class="rounded-lg border border-white/20 px-4 py-2 text-slate-200 disabled:opacity-50" @click="interfaceMode.backToModeChoice()">返回</button>
          <button :disabled="interfaceMode.busy" class="rounded-lg border border-white/10 px-4 py-2 text-slate-400 disabled:opacity-50" @click="interfaceMode.skipSetup()">不設定，先進入程式</button>
        </div>
      </template>
      <template v-else>
        <h1 id="interface-mode-title" class="text-2xl font-bold">正在自動準備</h1>
        <p class="text-sm text-slate-300">{{ interfaceMode.setupMessage }}</p>
        <div v-if="interfaceMode.runtimeInstallStatus" class="space-y-2 rounded-xl border border-white/10 p-4">
          <div class="flex items-center justify-between gap-4 text-sm">
            <p>翻譯引擎 · {{ interfaceMode.runtimeInstallStatus.message }}</p>
            <span class="shrink-0 tabular-nums text-slate-300">{{ Math.round(Math.min(1, Math.max(0, interfaceMode.runtimeInstallStatus.progress || 0)) * 100) }}%</span>
          </div>
          <progress
            class="w-full"
            :value="interfaceMode.runtimeInstallStatus.progress"
            :max="1"
            :aria-label="`翻譯引擎安裝進度 ${Math.round(Math.min(1, Math.max(0, interfaceMode.runtimeInstallStatus.progress || 0)) * 100)}%`"
          />
        </div>
        <div v-if="interfaceMode.localModelInstallStatus" class="space-y-2 rounded-xl border border-white/10 p-4">
          <p class="text-sm">翻譯模型 · {{ interfaceMode.localModelInstallStatus.message }}</p>
          <progress class="w-full" :value="interfaceMode.localModelInstallStatus.progress" :max="1" />
          <p class="text-xs text-slate-400">{{ Math.round(interfaceMode.localModelInstallStatus.progress * 100) }}%</p>
        </div>
      </template>
      <p v-if="interfaceMode.busy" role="status">{{ interfaceMode.setupMessage || '正在儲存選擇…' }}</p>
      <div v-if="interfaceMode.sidecarStatus" class="space-y-2" aria-label="CPU 語音辨識環境安裝進度">
        <progress class="w-full" :value="interfaceMode.sidecarStatus.progress" :max="1" />
        <p class="text-sm text-slate-300">{{ Math.round(interfaceMode.sidecarStatus.progress * 100) }}% · {{ interfaceMode.sidecarStatus.message }}</p>
      </div>
      <p v-if="interfaceMode.error" role="alert" class="text-red-300">{{ interfaceMode.error }}</p>
      <div v-if="interfaceMode.preparingModels" class="space-y-3" aria-label="ASR 模型準備進度">
        <div v-for="model in interfaceMode.modelProgress" :key="model.id" class="rounded-xl border border-white/15 p-3">
          <p class="text-sm">{{ model.label }} · {{ Math.round(model.progress * 100) }}%</p>
          <progress class="w-full" :value="model.progress" :max="1" />
          <p class="text-xs text-slate-300">{{ model.message }}</p>
        </div>
        <button type="button" class="rounded-lg border border-amber-400/40 px-4 py-2 text-sm font-bold text-amber-100 focus-visible:outline-none" @click="interfaceMode.cancelPreparation()">取消模型下載</button>
      </div>
      <div v-if="interfaceMode.pendingMode && !interfaceMode.busy && interfaceMode.error && interfaceMode.onboardingStep === 'translation'" class="flex flex-wrap gap-2">
        <button class="rounded-lg border px-4 py-2" @click="interfaceMode.translationChoice === 'local' ? interfaceMode.configureLocal() : interfaceMode.translationChoice === 'cloud' ? interfaceMode.configureCloud() : interfaceMode.translationChoice === 'none' ? interfaceMode.configureTranscriptOnly() : undefined">重試準備環境</button>
        <button class="rounded-lg border px-4 py-2" @click="interfaceMode.openExistingResources()">使用本機已有檔案</button>
        <button class="rounded-lg border px-4 py-2" @click="interfaceMode.skipSetup()">稍後設定</button>
      </div>
    </section>
  </div>
  <div v-else class="commercial-shell flex h-screen w-screen flex-col overflow-hidden bg-slate-950 text-white font-sans md:flex-row">
    <!-- Mobile Header -->
    <header class="commercial-mobile-header relative z-40 flex h-14 flex-shrink-0 items-center justify-between border-b border-white/10 bg-slate-950/95 px-4 backdrop-blur md:hidden">
      <div class="flex min-w-0 items-center gap-2.5">
        <BrandIcon />
        <div class="min-w-0">
          <h1 class="truncate text-[11px] font-bold uppercase tracking-[0.16em] text-white">Stream Translator</h1>
          <p class="mt-0.5 text-[11px] font-semibold tracking-wide text-indigo-300/60">即時字幕翻譯系統</p>
        </div>
      </div>
      <button
        type="button"
        class="flex h-11 w-11 items-center justify-center rounded-xl border border-white/10 bg-white/5 text-lg text-white transition active:scale-95 active:bg-white/10"
        :aria-expanded="isMobileMenuOpen"
        aria-label="開啟導覽選單"
        @click="isMobileMenuOpen = true"
      >
        ☰
      </button>
    </header>

    <Transition name="drawer-fade">
      <button
        v-if="isMobileMenuOpen"
        type="button"
        class="fixed inset-0 z-40 bg-black/65 backdrop-blur-[2px] md:hidden"
        aria-label="關閉導覽選單"
        @click="isMobileMenuOpen = false"
      ></button>
    </Transition>

    <!-- Left Sidebar -->
    <aside
      :class="[
        'commercial-sidebar',
        'fixed inset-y-0 right-0 z-50 flex w-[min(19rem,86vw)] flex-shrink-0 flex-col justify-between border-l border-white/10 bg-slate-950/98 shadow-2xl transition-transform duration-200 md:static md:z-auto md:w-60 md:translate-x-0 md:border-l-0 md:border-r md:bg-slate-950/95 md:shadow-none',
        isMobileMenuOpen ? 'translate-x-0' : 'translate-x-full'
      ]"
    >
      <div class="flex min-h-0 flex-1 flex-col">
        <!-- App Header / Logo -->
        <div class="commercial-brand shrink-0 p-5 border-b border-white/5 flex items-center gap-3">
          <BrandIcon />
          <div>
            <h1 class="text-xs font-bold text-white tracking-widest uppercase">Stream Translator</h1>
            <p class="mt-0.5 text-[11px] font-semibold tracking-wide text-indigo-300/60">即時字幕翻譯系統</p>
          </div>
          <button
            type="button"
            class="ml-auto flex h-11 w-11 items-center justify-center rounded-lg border border-white/10 bg-white/5 text-white/70 md:hidden"
            aria-label="關閉導覽選單"
            @click="isMobileMenuOpen = false"
          >
            ✕
          </button>
        </div>

        <!-- Navigation Links -->
        <div class="commercial-navigation min-h-0 flex-1 py-4 px-3 space-y-5 overflow-y-auto custom-scrollbar">
          <!-- Core Control Section -->
          <div>
            <div class="mb-2 px-2 text-[11px] font-bold uppercase tracking-wider text-white/30">核心功能</div>
            <div class="space-y-0.5">
              <button
                v-for="item in primaryNavigation"
                :key="item.id"
                :aria-current="route.path === item.path ? 'page' : undefined"
                @click="navigateTo(item.path)"
                :class="[
                  'w-full flex items-center py-2 px-2.5 font-semibold text-left transition-all duration-200 rounded-lg text-xs',
                  route.path === item.path
                    ? 'bg-gradient-to-r from-blue-600/30 to-indigo-600/30 text-white border-l-4 border-blue-500 font-bold shadow-md shadow-blue-500/5'
                    : 'text-white/60 hover:bg-white/5 hover:text-white'
                ]"
              >
                <AppIcon :name="item.id" />
                {{ item.name }}
              </button>
            </div>
          </div>

          <!-- Settings Groups -->
          <div v-for="group in visibleSettingsGroups" :key="group.groupName">
            <div class="mb-2 px-2 text-[11px] font-bold uppercase tracking-wider text-white/30">{{ group.groupName }}</div>
            <div class="space-y-0.5">
              <button
                v-for="tab in group.items"
                :key="tab.id"
                :aria-current="isTabActive(tab.id) ? 'page' : undefined"
                @click="tab.path ? navigateTo(tab.path) : navigateTo('/settings', tab.id)"
                :class="[
                  'w-full flex items-center py-2 px-2.5 font-semibold text-left transition-all duration-200 rounded-lg text-xs',
                  isTabActive(tab.id)
                    ? 'bg-gradient-to-r from-blue-600/30 to-indigo-600/30 text-white border-l-4 border-blue-500 font-bold shadow-md shadow-blue-500/5'
                    : 'text-white/60 hover:bg-white/5 hover:text-white'
                ]"
              >
                <AppIcon :name="(tab as SettingsNavItem).icon || tab.id" />
                {{ tab.name }}
              </button>
            </div>
          </div>
        </div>
      </div>

      <!-- Sidebar Footer -->
      <div class="shrink-0 p-4 border-t border-white/5 bg-black/10 space-y-2 text-xs text-white/60">
        <label for="interface-mode" class="block">介面模式</label>
        <UiSelect id="interface-mode" :model-value="interfaceMode.mode" :disabled="interfaceMode.busy || interfaceMode.localJobBusy"
          :title="interfaceMode.localJobBusy ? '下載或設定進行中，完成後才能切換模式' : undefined"
          :options="[{ value: 'simple', label: '簡單模式' }, { value: 'advanced', label: '進階模式' }]"
          button-class="w-full rounded-lg border border-white/20 bg-slate-900 p-2 text-white"
          @update:model-value="interfaceMode.select($event as 'simple' | 'advanced')" />
        <p v-if="interfaceMode.error" role="alert" class="text-red-300">{{ interfaceMode.error }}</p>
        <div v-if="appVersion" class="pt-2">v{{ appVersion }}</div>
      </div>
    </aside>

    <!-- Right Content Panel -->
    <main class="commercial-main app-scroll-surface relative min-h-0 min-w-0 flex-1 overflow-y-auto bg-gradient-to-br from-slate-950 via-slate-900 to-indigo-950/40">
      <div v-if="showRuntimeNotice || showSessionNotice || (route.path !== '/local-translation' && (restarting || restartError))" class="commercial-pending-banner" aria-live="polite">
        <div v-if="route.path !== '/local-translation' && (showRuntimeNotice || restarting || restartError)" class="pending-line">
          <div class="pending-message">
            <span>本機翻譯模型的設定已變更，需要重新啟動才會生效。</span>
            <button type="button" :disabled="restarting || llamaStore.isLoading" @click="restartLocalModel">{{ restarting ? '重新啟動中…' : '套用並重啟' }}</button>
            <span v-if="restartError" role="alert">{{ restartError }}</span>
          </div>
          <button type="button" aria-label="關閉本機模型設定提示" :disabled="restarting" @click="dismissedRuntime = true; restartError = ''">✕</button>
        </div>
        <div v-if="showSessionNotice" class="pending-line">
          <div class="pending-message">
            <span>翻譯或辨識設定已變更，會在下次開始轉譯時生效。</span>
            <button v-if="route.path !== '/'" type="button" @click="navigateTo('/')">前往即時轉譯</button>
          </div>
          <button type="button" aria-label="關閉轉譯設定提示" @click="dismissedSession = true">✕</button>
        </div>
      </div>
      <router-view />
    </main>
  </div>
</template>

<style scoped>
.commercial-pending-banner { margin: .75rem; padding: .5rem .75rem; border: 1px solid #e7b86766; border-radius: 10px; background: var(--fw-surface, #182235); color: #e7b867; font-size: .8125rem; line-height: 1.5; }
.pending-line { display: flex; align-items: flex-start; gap: .5rem; }
.pending-line + .pending-line { margin-top: .5rem; }
.pending-message { flex: 1; min-width: 0; display: flex; flex-wrap: wrap; align-items: center; gap: .35rem .75rem; overflow-wrap: anywhere; }
.commercial-pending-banner button { min-height: 36px; padding: .25rem .5rem; border: 1px solid #e7b86755; border-radius: 6px; color: inherit; background: #e7b86710; font: inherit; cursor: pointer; }
.commercial-pending-banner button:disabled { opacity: .5; cursor: wait; }
.commercial-pending-banner button:focus-visible { outline: 2px solid var(--fw-primary); outline-offset: 2px; }
.app-scroll-surface {
  background-color: rgb(2 6 23);
  overscroll-behavior: contain;
  isolation: isolate;
}
</style>

<style scoped>
.custom-scrollbar::-webkit-scrollbar {
  width: 4px;
}
.custom-scrollbar::-webkit-scrollbar-track {
  background: transparent;
}
.custom-scrollbar::-webkit-scrollbar-thumb {
  background: rgba(255, 255, 255, 0.08);
  border-radius: 9999px;
}
.custom-scrollbar::-webkit-scrollbar-thumb:hover {
  background: rgba(255, 255, 255, 0.2);
}

.fade-enter-active,
.fade-leave-active {
  transition: opacity 0.15s ease;
}

.fade-enter-from,
.fade-leave-to {
  opacity: 0;
}

.drawer-fade-enter-active,
.drawer-fade-leave-active {
  transition: opacity 0.2s ease;
}

.drawer-fade-enter-from,
.drawer-fade-leave-to {
  opacity: 0;
}
</style>
