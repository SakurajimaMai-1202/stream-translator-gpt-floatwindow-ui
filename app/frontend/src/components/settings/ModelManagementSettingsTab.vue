<script setup lang="ts">
import { asrEngineLabel, asrModelLabel } from '../../utils/asrModelLabels';
import { computed, defineAsyncComponent, ref, watch } from 'vue';
import { isAxiosError } from 'axios';
import { modelApi, type LegacyModel } from '../../services/api';
import { useSettingsTabBindings } from '../../composables/settings/settingsContext';
const AsrModelGroup = defineAsyncComponent(() => import('../AsrModelGroup.vue'));
const {
  applyModelStoragePath, cpuParakeetModels, cpuQwenModels, cpuSenseVoiceModels, deleteDownloadedModel, gpuParakeetModels, gpuQwenModels, gpuSenseVoiceModels, localConfig, managedDownloadedModels, modelDownloadStore, modelManagementBackend
} = useSettingsTabBindings();

const legacyModels = ref<LegacyModel[]>([]);
function legacySizeText(bytes: number) {
  return bytes < 1024 ** 3
    ? `${(bytes / 1024 ** 2).toFixed(2)} MB`
    : `${(bytes / 1024 ** 3).toFixed(2)} GB`;
}
const deletable = computed(() => legacyModels.value.filter(item => !item.manual_only));
const legacySize = computed(() =>
  legacySizeText(deletable.value.reduce((sum, item) => sum + (item.size_bytes ?? 0), 0))
);
const deleting = ref(false);
const downloadActive = computed(() => modelDownloadStore.activeTasks.length > 0);
const deleteErrors = ref<Record<string, string>>({});
const loadError = ref('');
let loadVersion = 0;

async function loadLegacyModels() {
  const version = ++loadVersion;
  loadError.value = '';
  try {
    const models = await modelApi.getLegacyModels();
    if (version === loadVersion) legacyModels.value = models;
  } catch {
    if (version === loadVersion) loadError.value = '無法讀取舊模型，請重新整理。';
  }
}

watch(() => modelDownloadStore.storageInfo?.storage_path, path => {
  if (!path) return;
  legacyModels.value = [];
  deleteErrors.value = {};
  void loadLegacyModels();
}, { immediate: true });

async function refreshModels() {
  const path = modelDownloadStore.storageInfo?.storage_path;
  await modelDownloadStore.refreshAll();
  if (path && path === modelDownloadStore.storageInfo?.storage_path) await loadLegacyModels();
}

async function deleteLegacy(items: LegacyModel[]) {
  if (deleting.value || downloadActive.value || !items.length) return;
  const target = items.length === 1 ? `「${items[0].label}」` : `全部 ${items.length} 個舊模型`;
  if (!confirm(`確定要刪除${target}嗎？刪除後無法復原。`)) return;
  deleting.value = true;
  deleteErrors.value = {};
  try {
    for (let offset = 0; offset < items.length; offset += 50) {
      const batch = items.slice(offset, offset + 50);
      const results = await modelApi.deleteLegacyModels(batch.map(item => item.id));
      for (const result of results) {
        if (result.status !== 'error') continue;
        const label = batch.find(item => item.id === result.id)?.label ?? result.id;
        deleteErrors.value[result.id] = `${label}：${result.message || '刪除失敗'}`;
      }
    }
  } catch (error) {
    deleteErrors.value.batch = isAxiosError(error) && error.response?.status === 409
      ? '模型下載中，請等待下載結束後再刪除舊模型。' : '舊模型刪除失敗，請稍後再試。';
  } finally {
    await refreshModels();
    deleting.value = false;
  }
}
</script>

<template>
          <div class="settings-paint-section apple-settings apple-asr">
            <header class="apple-page-header"><h2>ASR 模型管理</h2><p>依執行環境挑選語音模型，查看下載狀態與本機檔案。</p></header>
            <div class="apple-backend-choice" role="group" aria-label="ASR 模型執行環境">
              <button type="button" :aria-pressed="modelManagementBackend === 'gpu'" @click="modelManagementBackend = 'gpu'" :class="['px-4 py-2 rounded-lg font-semibold transition', modelManagementBackend === 'gpu' ? 'bg-blue-600 text-white' : 'text-white/60 hover:bg-white/10']">GPU 原生模型</button>
              <button type="button" :aria-pressed="modelManagementBackend === 'cpu'" @click="modelManagementBackend = 'cpu'" :class="['px-4 py-2 rounded-lg font-semibold transition', modelManagementBackend === 'cpu' ? 'bg-cyan-600 text-white' : 'text-white/60 hover:bg-white/10']">Sherpa-ONNX CPU 模型</button>
            </div>

            <div class="bg-cyan-500/10 rounded-xl p-4 border border-cyan-500/20">
              <p class="text-cyan-200 text-sm">
                <template v-if="modelManagementBackend === 'cpu'">此分頁下載 Sherpa-ONNX 專用 INT8 ONNX bundle，不能與同名的 PyTorch／NeMo GPU 模型互換。</template>
                <template v-else>此分頁管理 GPU 原生模型；模型格式與 Sherpa-ONNX CPU bundle 分開。</template>
              </p>
              <p class="text-white/50 text-xs mt-2">
                <template v-if="modelManagementBackend === 'cpu'">模型儲存在 models\\sherpa-onnx，使用 CPU 離線推論，不需要 CUDA、ROCm 或 PyTorch；只列出目前已支援的 bundle。</template>
                <template v-else>GPU 使用 Hugging Face／ModelScope cache；GPU 與 CPU 兩種格式可同時存在。</template>
              </p>
            </div>

            <div v-if="modelDownloadStore.errorMessage" class="p-3 rounded-lg border border-red-500/40 bg-red-500/20 text-red-200 text-sm">
              {{ modelDownloadStore.errorMessage }}
            </div>
            <div v-if="modelDownloadStore.successMessage" class="p-3 rounded-lg border border-green-500/40 bg-green-500/20 text-green-200 text-sm">
              {{ modelDownloadStore.successMessage }}
            </div>

            <AsrModelGroup
              :title="asrEngineLabel('qwen3-asr')"
              engine="qwen3-asr"
              :compute-backend="modelManagementBackend"
              :models="modelManagementBackend === 'cpu' ? cpuQwenModels : gpuQwenModels"
            />
            <AsrModelGroup
              :title="asrEngineLabel('sensevoice')"
              engine="sensevoice"
              :compute-backend="modelManagementBackend"
              :models="modelManagementBackend === 'cpu' ? cpuSenseVoiceModels : gpuSenseVoiceModels"
            />
            <AsrModelGroup
              :title="asrEngineLabel('parakeet-ctc-ja')"
              engine="parakeet-ctc-ja"
              :compute-backend="modelManagementBackend"
              :models="modelManagementBackend === 'cpu' ? cpuParakeetModels : gpuParakeetModels"
            />

            <details class="apple-disclosure"><summary>模型儲存位置<span>路徑與資料夾</span></summary><div class="apple-disclosure-body">

              <label class="block text-white/70 text-sm mb-1">自訂位置（留空使用程式旁的預設位置）</label>
              <div class="flex flex-col lg:flex-row gap-2">
                <input
                  v-model="localConfig.models.storage_path"
                  type="text"
                  placeholder="例如 D:\\StreamTranslatorModels"
                  class="flex-1 px-3 py-2 bg-white/5 border border-white/20 rounded-lg text-white placeholder-white/30 focus:outline-none focus:border-blue-400"
                />
                <button @click="applyModelStoragePath" class="px-4 py-2 rounded-lg bg-blue-600 hover:bg-blue-700 text-white font-semibold transition">
                  套用路徑
                </button>
                <button @click="modelDownloadStore.openStorage()" class="px-4 py-2 rounded-lg bg-white/10 hover:bg-white/20 text-white font-semibold transition">
                  開啟資料夾
                </button>
              </div>
              <p class="text-white/50 text-xs mt-2 break-all">
                目前位置：{{ modelDownloadStore.storageInfo?.storage_path || '讀取中...' }}
              </p>
              <p class="text-yellow-200/70 text-xs mt-1">
                變更位置不會自動搬移既有模型；需要保留時請搬移 huggingface、modelscope 與 sherpa-onnx 子資料夾。
              </p>
            </div></details>

            <div class="bg-white/5 rounded-xl p-5 border border-white/10">
              <div class="flex items-center justify-between mb-3">
                <h3 class="text-lg font-semibold text-blue-300">已下載模型</h3>
                <button
                  @click="refreshModels"
                  class="px-3 py-1.5 rounded-lg text-sm bg-white/10 hover:bg-white/20 text-white transition"
                >
                  重新整理
                </button>
              </div>

              <div v-if="managedDownloadedModels.length === 0" class="text-white/50 text-sm">
                尚無已下載模型
              </div>
              <div v-else class="space-y-2">
                <div v-for="item in managedDownloadedModels" :key="`${item.compute_backend}-${item.engine}-${item.repo_id}`" class="p-3 rounded-lg bg-black/20 border border-white/10">
                  <div class="flex items-center justify-between gap-4">
                    <div class="min-w-0 flex-1">
                      <div class="text-white font-medium break-all">{{ asrModelLabel(item.model_id) }}</div>
                      <div v-if="asrModelLabel(item.model_id) !== item.model_id" class="text-xs text-white/50 mt-1 break-all">{{ item.model_id }}</div>
                      <div class="text-xs text-white/50 mt-1 break-all">{{ item.compute_backend.toUpperCase() }} · {{ asrEngineLabel(item.engine) }} · {{ item.repo_id }}</div>
                    </div>
                    <div class="flex shrink-0 items-center gap-3">
                      <div class="text-sm text-white/70">{{ modelDownloadStore.formatSize(item.size_bytes) }}</div>
                      <button
                        @click="deleteDownloadedModel(item.engine, item.model_id, item.compute_backend)"
                        class="px-3 py-1.5 rounded-lg text-sm bg-red-500/20 hover:bg-red-500/30 border border-red-500/30 text-red-200 transition"
                      >
                        刪除
                      </button>
                    </div>
                  </div>
                </div>
              </div>
            </div>
            <div v-if="loadError || Object.keys(deleteErrors).length" role="alert" class="text-red-300 text-sm break-all">
              <p v-if="loadError">{{ loadError }}</p>
              <p v-for="(message, id) in deleteErrors" :key="id">{{ message }}</p>
            </div>
            <section v-if="legacyModels.length" class="bg-white/5 rounded-xl p-5 border border-white/10 space-y-3" :aria-busy="deleting">
              <div class="flex flex-wrap items-center justify-between gap-3">
                <div>
                  <h3 class="text-lg font-semibold text-blue-300">已不再支援的舊模型</h3>
                  <p class="text-sm text-white/70">共 {{ legacyModels.length }} 個<span v-if="deletable.length">，可刪除項目佔 {{ legacySize }}</span></p>
                </div>
                <button v-if="deletable.length" type="button" :disabled="deleting || downloadActive" @click="deleteLegacy(deletable)"
                  class="px-3 py-1.5 rounded-lg text-sm bg-red-500/20 hover:bg-red-500/30 text-red-200 disabled:opacity-50">
                  全部刪除
                </button>
              </div>
              <p class="text-sm text-white/70">這些模型已從程式移除，不會再被使用，刪除可釋放硬碟空間。</p>
              <p v-if="deleting || downloadActive" role="status" class="text-sm text-blue-300">
                {{ deleting ? '正在刪除舊模型…' : '請等待模型下載結束後再刪除。' }}
              </p>
              <div v-for="item in legacyModels" :key="item.id" class="flex items-center gap-3 p-3 rounded-lg bg-black/20 border border-white/10">
                <span class="flex-1 break-words">{{ item.label }}</span>
                <span v-if="item.size_bytes !== null" class="text-sm text-white/70">{{ legacySizeText(item.size_bytes) }}</span>
                <button v-if="!item.manual_only" type="button" :disabled="deleting || downloadActive" @click="deleteLegacy([item])"
                  class="px-3 py-1.5 rounded-lg text-sm bg-red-500/20 hover:bg-red-500/30 text-red-200 disabled:opacity-50">
                  刪除
                </button>
              </div>
            </section>
          </div>
</template>

<style scoped src="./settings-shared.css"></style>
