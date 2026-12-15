import { CPU_ONLY_PARAKEET_MODELS } from '../../utils/asrCapabilities';
import { useStatusSync } from '../useStatusSync';
import { ref, computed, type Ref } from 'vue';
import { runtimeApi, type CpuAsrSidecarInstallStatus, type ModelComputeBackend, type ModelEngine } from '../../services/api';
import type { useTranslationStore } from '../../stores/translation';
import type { useModelDownloadStore } from '../../stores/modelDownload';
import type { useTranscriptionSettings } from './useTranscriptionSettings';

export function useAsrModelManagement(localConfig: Ref<any>, store: ReturnType<typeof useTranslationStore>, modelDownloadStore: ReturnType<typeof useModelDownloadStore>, transcription: ReturnType<typeof useTranscriptionSettings>) {
  const { runtimeStatus, effectiveAsrComputeBackend, allQwenModels, allSenseVoiceModels, allParakeetModels, allowedQwen3AsrModels, allowedSenseVoiceModels, allowedParakeetModels } = transcription;
  const modelManagementBackend = ref<ModelComputeBackend>(effectiveAsrComputeBackend.value);
  const cpuQwenModels = ['Qwen/Qwen3-ASR-0.6B', 'Qwen/Qwen3-ASR-1.7B'];
  const cpuSenseVoiceModels = ['iic/SenseVoiceSmall'];
  const cpuParakeetModels = ['nvidia/parakeet-tdt-0.6b-v3', ...CPU_ONLY_PARAKEET_MODELS];
  const gpuQwenModels = computed(() => allQwenModels.filter(model => runtimeStatus.value?.capabilities?.qwen3_asr_model_ids?.includes(model) ?? true));
  const gpuSenseVoiceModels = computed(() => runtimeStatus.value?.capabilities?.sensevoice_model_ids || allSenseVoiceModels);
  const gpuParakeetModels = computed(() => allParakeetModels.filter(model => !CPU_ONLY_PARAKEET_MODELS.includes(model) && (runtimeStatus.value?.capabilities?.parakeet_model_ids?.includes(model) ?? true)));
  const managedDownloadedModels = computed(() =>
    modelDownloadStore.downloadedModels.filter((item) => item.compute_backend === modelManagementBackend.value && (
      (item.engine === 'qwen3-asr' && cpuQwenModels.includes(item.model_id))
      || (item.engine === 'sensevoice' && cpuSenseVoiceModels.includes(item.model_id))
      || (item.engine === 'parakeet-ctc-ja' && cpuParakeetModels.includes(item.model_id))
    ))
  );
  const cpuAsrSidecarStatus = ref<CpuAsrSidecarInstallStatus | null>(null);
  const cpuAsrOfflineArchive = ref('');
  const cpuAsrSidecarBusy = computed(() =>
    ['starting', 'downloading', 'verifying', 'installing'].includes(cpuAsrSidecarStatus.value?.status || '')
  );
  const canInstallCpuAsrSidecar = computed(() =>
    ['cuda', 'rocm'].includes(runtimeStatus.value?.profile || '')
    && !cpuAsrSidecarBusy.value
  );
  const canCancelCpuAsrSidecar = computed(() =>
    cpuAsrSidecarBusy.value && cpuAsrSidecarStatus.value?.status !== 'installing'
  );
  const sidecarSync = useStatusSync('cpu_asr_sidecar.status', async () => ({ data: await runtimeApi.getCpuAsrSidecarStatus() }), async (payload) => {
    if (cpuAsrSidecarStatus.value?.status !== 'completed' && payload.data.status === 'completed') {
      runtimeApi.invalidateCpuAsrBenchmark();
    }
    cpuAsrSidecarStatus.value = payload.data;
    if (!cpuAsrSidecarBusy.value && payload.data.installed) await store.loadRuntimeStatus();
  });

  function stopCpuAsrSidecarPolling() { sidecarSync.stop(); }

  async function refreshCpuAsrSidecarStatus() {
    try {
      cpuAsrSidecarStatus.value = await runtimeApi.getCpuAsrSidecarStatus();
    } catch (error: any) {
      cpuAsrSidecarStatus.value = {
        status: 'error', progress: 0, message: '', installed: false, restart_required: false,
        bytes_downloaded: 0, bytes_total: 0, version: '', asset_name: '',
        healthy: false, health_error: '',
        error: error?.response?.data?.detail || error?.message || '無法取得 sidecar 狀態',
      };
    }
    if (!cpuAsrSidecarBusy.value) {
      if (cpuAsrSidecarStatus.value.installed) await store.loadRuntimeStatus();
    }
  }

  async function installCpuAsrSidecar() {
    try {
      cpuAsrSidecarStatus.value = await runtimeApi.installCpuAsrSidecar();
    } catch (error: any) {
      cpuAsrSidecarStatus.value = {
        status: 'error', progress: 0, message: '', installed: false, restart_required: false,
        bytes_downloaded: 0, bytes_total: 0, version: '', asset_name: '',
        healthy: false, health_error: '',
        error: error?.response?.data?.detail || error?.message || '無法啟動 sidecar 安裝',
      };
      return;
    }
    void sidecarSync.refetch();
  }

  async function cancelCpuAsrSidecarInstall() {
    try {
      cpuAsrSidecarStatus.value = await runtimeApi.cancelCpuAsrSidecarInstall();
    } catch (error: any) {
      cpuAsrSidecarStatus.value = {
        ...(cpuAsrSidecarStatus.value || {
          status: 'error', progress: 0, message: '', installed: false, restart_required: false,
          bytes_downloaded: 0, bytes_total: 0, version: '', asset_name: '', healthy: false, health_error: '',
        }),
        status: 'error', error: error?.response?.data?.detail || error?.message || '無法取消 sidecar 安裝',
      };
    }
  }

  async function importCpuAsrSidecarOffline() {
    const archive = cpuAsrOfflineArchive.value.trim();
    if (!archive) return;
    try {
      cpuAsrSidecarStatus.value = await runtimeApi.importCpuAsrSidecar(archive);
      if (cpuAsrSidecarStatus.value.installed) await store.loadRuntimeStatus();
    } catch (error: any) {
      cpuAsrSidecarStatus.value = {
        ...(cpuAsrSidecarStatus.value || {
          status: 'error', progress: 0, message: '', installed: false, restart_required: false,
          bytes_downloaded: 0, bytes_total: 0, version: '', asset_name: '', healthy: false, health_error: '',
        }),
        status: 'error', error: error?.response?.data?.detail || error?.message || '離線 Runtime 匯入失敗',
      };
    }
  }

  const qwenModelList = computed(() =>
    allQwenModels.filter(modelId => allowedQwen3AsrModels.value.includes(modelId))
  );
  const senseVoiceModelList = computed(() =>
    allSenseVoiceModels.filter(modelId => allowedSenseVoiceModels.value.includes(modelId))
  );
  const parakeetModelList = computed(() =>
    allParakeetModels.filter(modelId => allowedParakeetModels.value.includes(modelId))
  );

  function getModelTask(engine: ModelEngine, modelId: string) {
    return modelDownloadStore.getTask(engine, modelId, modelManagementBackend.value);
  }

  function canStartDownload(engine: ModelEngine, modelId: string): boolean {
    const task = getModelTask(engine, modelId);
    return (!modelDownloadStore.isDownloaded(engine, modelId, modelManagementBackend.value)
      || modelDownloadStore.hasUpdate(engine, modelId, modelManagementBackend.value))
      && task?.status !== 'cancelling'
      && task?.status !== 'pending'
      && task?.status !== 'downloading';
  }

  async function startModelDownload(engine: ModelEngine, modelId: string) {
    await modelDownloadStore.startDownload(engine, modelId, modelManagementBackend.value);
  }

  function getModelStatusText(engine: ModelEngine, modelId: string): string {
    if (modelDownloadStore.hasUpdate(engine, modelId, modelManagementBackend.value)) return '有更新';
    if (modelDownloadStore.isDownloaded(engine, modelId, modelManagementBackend.value)) return '已下載';
    const task = getModelTask(engine, modelId);
    if (!task) return '尚未下載';
    if (task.status === 'pending') return '等待下載';
    if (task.status === 'downloading') return task.message || '下載中';
    if (task.status === 'completed') return '下載完成';
    if (task.status === 'failed') return task.error || task.message || '下載失敗';
    return task.message || task.status;
  }

  function getModelStatusClass(engine: ModelEngine, modelId: string): string {
    if (modelDownloadStore.hasUpdate(engine, modelId, modelManagementBackend.value)) return 'text-amber-300';
    if (modelDownloadStore.isDownloaded(engine, modelId, modelManagementBackend.value)) return 'text-emerald-300';
    const status = getModelTask(engine, modelId)?.status;
    if (status === 'failed') return 'text-red-300';
    if (status === 'pending' || status === 'downloading') return 'text-blue-300';
    return 'text-white/50';
  }

  async function applyModelStoragePath() {
    await store.saveConfig(localConfig.value);
    await modelDownloadStore.refreshAll();
  }

  async function deleteDownloadedModel(engine: ModelEngine, modelId: string, computeBackend: ModelComputeBackend) {
    if (!confirm(`確定要刪除模型「${modelId}」嗎？之後使用時需要重新下載。`)) return;
    await modelDownloadStore.deleteModel(engine, modelId, computeBackend);
  }


  return {
    modelManagementBackend,
    cpuQwenModels,
    cpuSenseVoiceModels,
    cpuParakeetModels,
    gpuQwenModels,
    gpuSenseVoiceModels,
    gpuParakeetModels,
    managedDownloadedModels,
    cpuAsrSidecarStatus,
    cpuAsrOfflineArchive,
    cpuAsrSidecarBusy,
    canInstallCpuAsrSidecar,
    canCancelCpuAsrSidecar,
    stopCpuAsrSidecarPolling,
    refreshCpuAsrSidecarStatus,
    installCpuAsrSidecar,
    cancelCpuAsrSidecarInstall,
    importCpuAsrSidecarOffline,
    qwenModelList,
    senseVoiceModelList,
    parakeetModelList,
    getModelTask,
    canStartDownload,
    startModelDownload,
    getModelStatusText,
    getModelStatusClass,
    applyModelStoragePath,
    deleteDownloadedModel,
  };
}
