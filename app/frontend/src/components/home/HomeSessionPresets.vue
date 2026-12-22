<script setup lang="ts">
import { ref, computed, onMounted, watch } from 'vue';
import { configApi, type SessionPreset } from '../../services/api';
import { useHomeContext } from '../../composables/home/homeContext';
import { coerceLanguageForModel } from '../../utils/asrCapabilities';

const {
  store,
  interfaceMode,
  selectedAsrModelId,
  runtimeCapabilities,
  selectedInputLanguage,
  selectedOutputLanguage,
  addLog,
} = useHomeContext();

const presets = ref<SessionPreset[]>([]);
const activePresetId = ref('');
const isBusy = ref(false);
const showSaveForm = ref(false);
const newPresetName = ref('');
const feedback = ref('');
const feedbackError = ref(false);

const isLocked = computed(() => store.isRunning || isBusy.value);

watch(
  () => store.config?.ui?.active_session_preset,
  (val) => {
    if (typeof val === 'string') {
      activePresetId.value = val;
    }
  },
  { immediate: true }
);

async function loadPresets() {
  try {
    const data = await configApi.getSessionPresets();
    presets.value = data.presets;
    activePresetId.value = data.active_session_preset;
  } catch {
    // Non-blocking: home stays usable even if preset list fails to load.
  }
}

function showMessage(text: string, isError = false) {
  feedback.value = text;
  feedbackError.value = isError;
  setTimeout(() => {
    if (feedback.value === text) feedback.value = '';
  }, 3000);
}

async function applyPreset(preset: SessionPreset) {
  if (isLocked.value) return;
  isBusy.value = true;
  try {
    const result = await configApi.applySessionPreset(preset.id);
    activePresetId.value = result.active_session_preset;
    store.applyConfigSnapshot(result.config);
    const rawLang = result.config?.transcription?.language;
    const nextInputLang = typeof rawLang === 'string' && rawLang
      ? (interfaceMode.isSimple
          ? rawLang
          : coerceLanguageForModel(runtimeCapabilities.value?.asr_model_capabilities, selectedAsrModelId.value, rawLang))
      : '';
    if (nextInputLang) {
      selectedInputLanguage.value = nextInputLang;
    }
    const nextOutputLang = result.config?.translation?.target_language;
    if (typeof nextOutputLang === 'string' && nextOutputLang) {
      selectedOutputLanguage.value = nextOutputLang;
    }
    const presetLang = preset.settings?.transcription?.language;
    const keptLang = Boolean(presetLang && nextInputLang && nextInputLang !== presetLang);
    addLog(`已套用場次設定檔：${preset.name}${keptLang ? '（目前語音模型不支援此輸入語言，已維持原語言）' : ''}`);
    showMessage(keptLang ? `已套用「${preset.name}」（輸入語言維持原模型支援語言）` : `已套用「${preset.name}」`);
  } catch (error: any) {
    const msg = error?.response?.data?.detail || error?.message || '套用失敗';
    showMessage(msg, true);
  } finally {
    isBusy.value = false;
  }
}

async function saveCurrentAsPreset() {
  const name = newPresetName.value.trim();
  if (!name || isLocked.value) return;
  isBusy.value = true;
  try {
    const result = await configApi.saveSessionPreset({ name });
    presets.value = result.presets;
    activePresetId.value = result.active_session_preset;
    newPresetName.value = '';
    showSaveForm.value = false;
    addLog(`已儲存自訂場次設定檔：${name}`);
    showMessage(`已儲存「${name}」`);
  } catch (error: any) {
    const msg = error?.response?.data?.detail || error?.message || '儲存失敗';
    showMessage(msg, true);
  } finally {
    isBusy.value = false;
  }
}

async function deletePreset(preset: SessionPreset) {
  if (preset.builtin || isLocked.value) return;
  isBusy.value = true;
  try {
    const result = await configApi.deleteSessionPreset(preset.id);
    presets.value = result.presets;
    activePresetId.value = result.active_session_preset;
    addLog(`已刪除自訂場次設定檔：${preset.name}`);
    showMessage(`已刪除「${preset.name}」`);
  } catch (error: any) {
    const msg = error?.response?.data?.detail || error?.message || '刪除失敗';
    showMessage(msg, true);
  } finally {
    isBusy.value = false;
  }
}

onMounted(() => {
  void loadPresets();
});
</script>

<template>
  <div v-if="presets.length > 0" class="mb-4 rounded-xl border border-white/10 bg-slate-900/60 px-3 py-2.5">
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div class="flex items-center gap-2">
        <span class="text-xs font-semibold tracking-wide text-slate-300">場次快速設定</span>
        <span v-if="feedback" class="text-xs" :class="feedbackError ? 'text-rose-300' : 'text-emerald-300'">
          {{ feedback }}
        </span>
      </div>
      <button
        type="button"
        class="rounded-md border border-white/15 bg-white/5 px-2 py-0.5 text-xs text-slate-200 transition hover:bg-white/10 disabled:opacity-40"
        :disabled="isLocked"
        @click="showSaveForm = !showSaveForm"
      >
        {{ showSaveForm ? '取消' : '＋ 儲存目前場次' }}
      </button>
    </div>

    <div class="mt-2 flex flex-wrap gap-1.5">
      <div
        v-for="preset in presets"
        :key="preset.id"
        class="inline-flex items-center rounded-lg border text-xs transition"
        :class="activePresetId === preset.id
          ? 'border-sky-400/70 bg-sky-500/20 text-sky-100'
          : 'border-white/10 bg-white/5 text-slate-200 hover:border-white/25 hover:bg-white/10'"
      >
        <button
          type="button"
          class="px-2.5 py-1 text-left font-medium disabled:opacity-45"
          :disabled="isLocked"
          :title="preset.description || preset.name"
          @click="applyPreset(preset)"
        >
          {{ preset.name }}
        </button>
        <button
          v-if="!preset.builtin"
          type="button"
          class="pr-2 pl-0.5 py-1 text-slate-400 hover:text-rose-300 disabled:opacity-40"
          :disabled="isLocked"
          :title="`刪除「${preset.name}」`"
          :aria-label="`刪除 ${preset.name}`"
          @click.stop="deletePreset(preset)"
        >
          ×
        </button>
      </div>
    </div>

    <form v-if="showSaveForm" class="mt-2.5 flex items-center gap-2" @submit.prevent="saveCurrentAsPreset">
      <input
        v-model="newPresetName"
        type="text"
        maxlength="40"
        placeholder="輸入場次名稱（例：星街雜談、Apex 多排）"
        class="min-w-0 flex-1 rounded-lg border border-white/15 bg-slate-950/80 px-2.5 py-1 text-xs text-slate-100 placeholder-slate-500 focus:border-sky-400 focus:outline-none"
        :disabled="isLocked"
      />
      <button
        type="submit"
        class="rounded-lg bg-sky-500/80 px-3 py-1 text-xs font-semibold text-white hover:bg-sky-500 disabled:opacity-40"
        :disabled="isLocked || !newPresetName.trim()"
      >
        儲存
      </button>
    </form>
  </div>
</template>
