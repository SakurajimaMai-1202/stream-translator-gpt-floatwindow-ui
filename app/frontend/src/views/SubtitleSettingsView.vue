<script setup lang="ts">
import { ref, onMounted, onUnmounted, watch, computed } from 'vue';
import { useRoute } from 'vue-router';

const route = useRoute();
const isStandalone = computed(() => route.path === '/subtitle-settings');
const settingsReady = ref(false);

// 基本顯示設定
const fontSize = ref(16);
const fontWeight = ref(700);
const showOriginal = ref(true);
const showTranslated = ref(true);
const showTimestamp = ref(true);
const showLatency = ref(true);
const position = ref<'top' | 'bottom'>('bottom');
const autoScroll = ref(true);
const typingEffect = ref(false);
const maxDisplayCount = ref(5);
const mousePassthrough = ref(false);

// 顏色設定
const textColor = ref('#55FFFF');
const translatedColor = ref('#FFDD00');
const timestampColor = ref('#FF5500');
const latencyColor = ref('#AAFF00');
const backgroundColor = ref('#FFFFFF');
const backgroundOpacity = ref(5);

// BroadcastChannel 用於跨視窗通訊
let settingsChannel: BroadcastChannel | null = null;
let saveTimer: ReturnType<typeof setTimeout> | null = null;
let isHydratingSettings = true;
let isApplyingNativePassthrough = false;
let pendingSettings: Partial<ReturnType<typeof buildSettings>> = {};

function onNativePassthroughChanged(event: Event) {
  const enabled = Boolean((event as CustomEvent<boolean>).detail);
  if (enabled === mousePassthrough.value) return;
  delete pendingSettings.mousePassthrough;
  isApplyingNativePassthrough = true;
  mousePassthrough.value = enabled;
  isApplyingNativePassthrough = false;
}

function buildSettings() {
  return {
    fontSize: fontSize.value,
    fontWeight: fontWeight.value,
    showOriginal: showOriginal.value,
    showTranslated: showTranslated.value,
    showTimestamp: showTimestamp.value,
    showLatency: showLatency.value,
    position: position.value,
    autoScroll: autoScroll.value,
    typingEffect: typingEffect.value,
    maxDisplayCount: maxDisplayCount.value,
    mousePassthrough: mousePassthrough.value,
    textColor: textColor.value,
    translatedColor: translatedColor.value,
    timestampColor: timestampColor.value,
    latencyColor: latencyColor.value,
    backgroundColor: backgroundColor.value,
    backgroundOpacity: backgroundOpacity.value
  };
}

async function saveSettings() {
  if (Object.keys(pendingSettings).length === 0) return;
  const changes = pendingSettings;
  pendingSettings = {};

  try {
    const response = await fetch('/api/config/subtitle_settings', {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(changes)
    });
    if (!response.ok) {
      throw new Error(`HTTP ${response.status}`);
    }
    console.log('字幕外觀已同步到後端');
  } catch (e) {
    // Keep the unsaved fields so the next partial PATCH still carries them.
    pendingSettings = { ...changes, ...pendingSettings };
    console.error('儲存字幕設定到後端失敗:', e);
  }
}

function scheduleSaveSettings(
  settings: ReturnType<typeof buildSettings>,
  changes: Partial<ReturnType<typeof buildSettings>>,
) {
  Object.assign(pendingSettings, changes);
  localStorage.setItem('subtitleSettings', JSON.stringify(settings));

  if (settingsChannel) {
    settingsChannel.postMessage(settings);
    console.log('設定已廣播到字幕視窗');
  }
  (window as any).pyqt?.updateNativeSubtitleSettings?.(JSON.stringify(changes));

  if (saveTimer !== null) {
    clearTimeout(saveTimer);
  }
  saveTimer = setTimeout(() => {
    saveTimer = null;
    void saveSettings();
  }, 350);
}

function hexToRgb(hex: string): string {
  const result = /^#?([a-f\d]{2})([a-f\d]{2})([a-f\d]{2})$/i.exec(hex);
  if (result) {
    return `${parseInt(result[1], 16)}, ${parseInt(result[2], 16)}, ${parseInt(result[3], 16)}`;
  }
  return '0, 0, 0';
}

async function loadSettingsFromBackend() {
  try {
    const response = await fetch('/api/config');
    if (!response.ok) {
      throw new Error(`HTTP ${response.status}`);
    }
    const data = await response.json();
    const config = data?.data ?? data;
    const settings = config?.subtitle_settings;
    if (!settings) return false;

    fontSize.value = settings.fontSize ?? fontSize.value;
    fontWeight.value = settings.fontWeight ?? fontWeight.value;
    showOriginal.value = settings.showOriginal ?? showOriginal.value;
    showTranslated.value = settings.showTranslated ?? showTranslated.value;
    showTimestamp.value = settings.showTimestamp ?? showTimestamp.value;
    showLatency.value = settings.showLatency ?? showLatency.value;
    position.value = settings.position ?? position.value;
    autoScroll.value = settings.autoScroll ?? autoScroll.value;
    typingEffect.value = settings.typingEffect ?? typingEffect.value;
    maxDisplayCount.value = settings.maxDisplayCount ?? maxDisplayCount.value;
    mousePassthrough.value = settings.mousePassthrough ?? mousePassthrough.value;
    textColor.value = settings.textColor ?? textColor.value;
    translatedColor.value = settings.translatedColor ?? translatedColor.value;
    timestampColor.value = settings.timestampColor ?? timestampColor.value;
    latencyColor.value = settings.latencyColor ?? latencyColor.value;
    backgroundColor.value = settings.backgroundColor ?? backgroundColor.value;
    backgroundOpacity.value = settings.backgroundOpacity ?? backgroundOpacity.value;
    return true;
  } catch (e) {
    console.error('讀取字幕設定失敗:', e);
    return false;
  }
}

onMounted(async () => {
  window.addEventListener('native-subtitle-passthrough', onNativePassthroughChanged);
  // 初始化 BroadcastChannel
  try {
    settingsChannel = new BroadcastChannel('subtitle-settings');
    console.log('SubtitleSettingsView: BroadcastChannel 已初始化');
  } catch (e) {
    console.error('BroadcastChannel 初始化失敗:', e);
  }
  
  const loaded = await loadSettingsFromBackend();
  if (!loaded) {
    const saved = localStorage.getItem('subtitleSettings');
    if (saved) {
      try {
        const settings = JSON.parse(saved);
        fontSize.value = settings.fontSize ?? fontSize.value;
        fontWeight.value = settings.fontWeight ?? fontWeight.value;
        showOriginal.value = settings.showOriginal ?? showOriginal.value;
        showTranslated.value = settings.showTranslated ?? showTranslated.value;
        showTimestamp.value = settings.showTimestamp ?? showTimestamp.value;
        showLatency.value = settings.showLatency ?? showLatency.value;
        position.value = settings.position ?? position.value;
        autoScroll.value = settings.autoScroll ?? autoScroll.value;
        typingEffect.value = settings.typingEffect ?? typingEffect.value;
        maxDisplayCount.value = settings.maxDisplayCount ?? maxDisplayCount.value;
        mousePassthrough.value = settings.mousePassthrough ?? mousePassthrough.value;
        textColor.value = settings.textColor ?? textColor.value;
        translatedColor.value = settings.translatedColor ?? translatedColor.value;
        timestampColor.value = settings.timestampColor ?? timestampColor.value;
        latencyColor.value = settings.latencyColor ?? latencyColor.value;
        backgroundColor.value = settings.backgroundColor ?? backgroundColor.value;
        backgroundOpacity.value = settings.backgroundOpacity ?? backgroundOpacity.value;
      } catch (e) {
        console.error('載入字幕設定失敗:', e);
      }
    }
  }
  isHydratingSettings = false;
  settingsReady.value = true;
});

onUnmounted(() => {
  window.removeEventListener('native-subtitle-passthrough', onNativePassthroughChanged);
  if (saveTimer !== null) {
    clearTimeout(saveTimer);
    saveTimer = null;
    void saveSettings();
  }
  if (settingsChannel) {
    settingsChannel.close();
  }
});

watch(buildSettings, (settings, previousSettings) => {
  if (isHydratingSettings || isApplyingNativePassthrough) return;
  const changes = Object.fromEntries(
    (Object.keys(settings) as (keyof typeof settings)[])
      .filter(key => settings[key] !== previousSettings[key])
      .map(key => [key, settings[key]]),
  );
  if (Object.keys(changes).length > 0) scheduleSaveSettings(settings, changes);
}, { flush: 'sync' });

const activeTab = ref<'display' | 'color'>('display');
</script>

<template>
  <div :class="[
    'fw-page commercial-page commercial-subtitle-settings',
    isStandalone ? 'h-screen bg-slate-950 p-4 sm:p-6 overflow-y-auto' : 'p-4 sm:p-5 max-w-3xl mx-auto'
  ]">
    <!-- Header -->
    <div class="fw-page-header flex items-center justify-between mb-5 border-b border-white/5 pb-2.5">
      <h1 class="text-xl font-semibold text-white tracking-tight">字幕外觀設定</h1>
    </div>

    <!-- Content Card -->
    <div v-if="!settingsReady" class="fw-panel commercial-panel p-6 min-h-[460px]" aria-busy="true">
      <div class="animate-pulse space-y-6"><div class="h-9 rounded-lg bg-white/10"></div><div class="h-4 w-40 rounded bg-white/10"></div><div class="h-12 rounded-lg bg-white/5"></div><div class="h-40 rounded-xl bg-white/5"></div></div>
      <p class="text-white/40 text-sm mt-6">正在讀取字幕外觀…</p>
    </div>
    <div v-else class="fw-panel commercial-panel p-6">
      <!-- 分頁標籤 -->
      <div class="subtitle-settings-tabs flex border-b border-white/10 mb-6">
        <button
          @click="activeTab = 'display'"
          :class="['flex-1 min-h-11 py-2 text-sm font-semibold transition', activeTab === 'display' ? 'text-blue-400 border-b-2 border-blue-400 font-bold' : 'text-white/60 hover:text-white']"
        >顯示配置</button>
        <button
          @click="activeTab = 'color'"
          :class="['flex-1 min-h-11 py-2 text-sm font-semibold transition', activeTab === 'color' ? 'text-blue-400 border-b-2 border-blue-400 font-bold' : 'text-white/60 hover:text-white']"
        >色彩與預覽</button>
      </div>

      <!-- 預覽固定在分頁內容上方，彈窗再矮也能先看到目前效果 -->
      <div class="mb-6 pb-6 border-b border-white/20">
        <p class="text-white/90 text-sm mb-1 font-medium">範例字幕預覽</p>
        <p class="mb-3 text-sm leading-5 text-white/55">下方內容只用來調整位置、大小與透明度；不會加入字幕歷史或匯出檔。</p>
        <div
          :style="{
            fontSize: Math.min(fontSize * 0.5, 20) + 'px',
            fontWeight: fontWeight,
            backgroundColor: `rgba(${hexToRgb(backgroundColor)}, ${backgroundOpacity / 100})`
          }"
          class="p-4 rounded-lg text-center"
        >
          <div v-if="showTimestamp || showLatency" class="mb-1 font-mono" style="font-size: 10px; opacity: 0.78">
            <span v-if="showTimestamp" :style="{ color: timestampColor }">00:00:10</span>
            <span v-if="showLatency" :style="{ color: latencyColor }">
              <span v-if="showTimestamp"> · </span>ASR 420ms · 排隊 35ms · 翻譯 1.21s · 總計 2.08s
            </span>
          </div>
          <div v-if="showOriginal" :style="{ color: textColor, textShadow: '1px 1px 3px rgba(0,0,0,0.8)' }">こんにちは</div>
          <div v-if="showTranslated" :style="{ color: translatedColor, textShadow: '1px 1px 3px rgba(0,0,0,0.8)' }" class="font-bold mt-1">你好</div>
        </div>
      </div>

      <!-- 顯示設定 -->
      <div v-show="activeTab === 'display'" class="space-y-6">
        <!-- 字體大小 -->
        <div>
          <label class="block text-white/90 text-sm mb-2 font-medium">字體大小: {{ fontSize }}px</label>
          <input v-model.number="fontSize" type="range" min="16" max="80" class="subtitle-settings-range w-full accent-blue-500 h-2" />
        </div>

        <!-- 字體粗細 -->
        <div>
          <label class="block text-white/90 text-sm mb-2 font-medium">字體粗細: {{ fontWeight }}</label>
          <input v-model.number="fontWeight" type="range" min="300" max="900" step="100" class="subtitle-settings-range w-full accent-blue-500 h-2" />
        </div>

        <!-- 位置 -->
        <div>
          <label class="block text-white/90 text-sm mb-3 font-medium">位置</label>
          <div class="flex gap-3">
            <button
              @click="position = 'top'"
              :class="['flex-1 py-3 rounded-lg font-semibold transition', position === 'top' ? 'bg-blue-600 text-white shadow-lg' : 'bg-white/10 text-white hover:bg-white/20']"
            >頂部</button>
            <button
              @click="position = 'bottom'"
              :class="['flex-1 py-3 rounded-lg font-semibold transition', position === 'bottom' ? 'bg-blue-600 text-white shadow-lg' : 'bg-white/10 text-white hover:bg-white/20']"
            >底部</button>
          </div>
        </div>

        <!-- 顯示數量 -->
        <div>
          <label class="block text-white/90 text-sm mb-2 font-medium">顯示字幕數量: {{ maxDisplayCount }}</label>
          <input v-model.number="maxDisplayCount" type="range" min="1" max="100" class="subtitle-settings-range w-full accent-blue-500 h-2" />
        </div>

        <!-- 顯示選項 -->
        <label class="flex items-start gap-3 rounded-lg border border-white/10 bg-white/5 p-3 cursor-pointer">
          <input v-model="mousePassthrough" type="checkbox" class="mt-0.5 w-5 h-5 accent-blue-500" />
          <span><strong class="block text-white text-sm">滑鼠穿透字幕視窗</strong><small class="block mt-1 text-white/60">開啟後可點擊字幕後方的畫面；請回到這裡關閉，才能拖曳或調整字幕視窗。</small></span>
        </label>
        <div class="space-y-3 pt-2">
          <label class="flex items-center gap-3 cursor-pointer group">
            <input v-model="showOriginal" type="checkbox" class="w-5 h-5 accent-blue-500" />
            <span class="text-white text-sm group-hover:text-blue-300 transition">顯示原文</span>
          </label>
          <label class="flex items-center gap-3 cursor-pointer group">
            <input v-model="showTranslated" type="checkbox" class="w-5 h-5 accent-blue-500" />
            <span class="text-white text-sm group-hover:text-blue-300 transition">顯示翻譯</span>
          </label>
          <label class="flex items-center gap-3 cursor-pointer group">
            <input v-model="showTimestamp" type="checkbox" class="w-5 h-5 accent-blue-500" />
            <span class="text-white text-sm group-hover:text-blue-300 transition">顯示時間戳</span>
          </label>
          <label class="flex items-center gap-3 cursor-pointer group">
            <input v-model="showLatency" type="checkbox" class="w-5 h-5 accent-blue-500" />
            <span class="text-white text-sm group-hover:text-blue-300 transition">顯示處理延遲</span>
          </label>
          <label class="flex items-center gap-3 cursor-pointer group">
            <input v-model="autoScroll" type="checkbox" class="w-5 h-5 accent-blue-500" />
            <span class="text-white text-sm group-hover:text-blue-300 transition">自動捲動</span>
          </label>
          <label class="flex items-center gap-3 cursor-pointer group">
            <input v-model="typingEffect" type="checkbox" class="w-5 h-5 accent-blue-500" />
            <span class="text-white text-sm group-hover:text-blue-300 transition">逐字顯示效果</span>
          </label>
        </div>
      </div>

      <!-- 顏色設定 -->
      <div v-show="activeTab === 'color'" class="space-y-6">
        <div class="grid grid-cols-2 gap-6">
          <div>
            <label class="block text-white/90 text-sm mb-2 font-medium">原文顏色</label>
            <input v-model="textColor" type="color" class="w-full h-12 rounded-lg cursor-pointer bg-transparent border-2 border-white/20" />
            <p class="text-white/50 text-xs mt-1">{{ textColor }}</p>
          </div>
          <div>
            <label class="block text-white/90 text-sm mb-2 font-medium">翻譯顏色</label>
            <input v-model="translatedColor" type="color" class="w-full h-12 rounded-lg cursor-pointer bg-transparent border-2 border-white/20" />
            <p class="text-white/50 text-xs mt-1">{{ translatedColor }}</p>
          </div>
          <div>
            <label class="block text-white/90 text-sm mb-2 font-medium">時間碼顏色</label>
            <input v-model="timestampColor" type="color" class="w-full h-12 rounded-lg cursor-pointer bg-transparent border-2 border-white/20" />
            <p class="text-white/50 text-xs mt-1">{{ timestampColor }}</p>
          </div>
          <div>
            <label class="block text-white/90 text-sm mb-2 font-medium">延遲文字顏色</label>
            <input v-model="latencyColor" type="color" class="w-full h-12 rounded-lg cursor-pointer bg-transparent border-2 border-white/20" />
            <p class="text-white/50 text-xs mt-1">{{ latencyColor }}</p>
          </div>
        </div>
        
        <div>
          <label class="block text-white/90 text-sm mb-2 font-medium">背景顏色</label>
          <input v-model="backgroundColor" type="color" class="w-full h-12 rounded-lg cursor-pointer bg-transparent border-2 border-white/20" />
          <p class="text-white/50 text-xs mt-1">{{ backgroundColor }}</p>
        </div>

        <div>
          <label class="block text-white/90 text-sm mb-2 font-medium">背景透明度: {{ backgroundOpacity }}%</label>
          <input v-model.number="backgroundOpacity" type="range" min="0" max="100" class="subtitle-settings-range w-full accent-blue-500 h-2" />
        </div>

      </div>

    </div>
  </div>
</template>

<style scoped>
.commercial-subtitle-settings { color:var(--fw-text); }
.commercial-subtitle-settings .fw-panel { background:var(--fw-surface); border:1px solid var(--fw-border); border-radius:16px; }
.commercial-subtitle-settings button { min-height:44px; }
.commercial-subtitle-settings button:active { opacity:.8; }
.commercial-subtitle-settings :is(button,input):focus-visible { outline:2px solid var(--fw-accent); outline-offset:3px; }
.commercial-subtitle-settings label:has(input[type="checkbox"]) { min-height:44px; }
.subtitle-settings-tabs button { border-radius:8px 8px 0 0; }
.subtitle-settings-range { min-height:32px; cursor:pointer; }
@media (max-width:480px) { .commercial-subtitle-settings .fw-panel { padding:18px; } }
@media (prefers-reduced-motion:reduce) { .commercial-subtitle-settings * { transition:none !important; animation:none !important; } }
</style>
