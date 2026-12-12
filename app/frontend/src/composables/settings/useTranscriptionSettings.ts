import { asrModelLabel } from '../../utils/asrModelLabels';
import { computed, type Ref } from 'vue';
import type { useTranslationStore } from '../../stores/translation';
import type { UiSelectOption } from '../../components/UiSelect.vue';
import {
  ASR_ENGINE_FLAGS, ASR_LANGUAGE_OPTIONS, COHERE_MODEL_IDS, CPU_ONLY_PARAKEET_MODELS,
  DEFAULT_GEMINI_ASR_MODEL, LOCAL_ASR_ENGINES, PARAKEET_V3_MODEL_ID, QWEN_ASR_MODELS, REMOTE_ASR_ENGINES,
  coerceLanguageForModel, getAsrEngine, isModelLanguageCompatible, languageOptionsForModel, migrateAsrSettings, type AsrEngine,
} from '../../utils/asrCapabilities';

export function useTranscriptionSettings(localConfig: Ref<any>, store: ReturnType<typeof useTranslationStore>) {
  const allQwenModels = QWEN_ASR_MODELS;
  const allSenseVoiceModels = ['iic/SenseVoiceSmall'];
  const allParakeetModels = [PARAKEET_V3_MODEL_ID, ...CPU_ONLY_PARAKEET_MODELS];

  const allQwen3AsrModelOptions: UiSelectOption[] = [
    { value: 'Qwen/Qwen3-ASR-1.7B', label: asrModelLabel('Qwen/Qwen3-ASR-1.7B') },
    { value: 'Qwen/Qwen3-ASR-0.6B', label: asrModelLabel('Qwen/Qwen3-ASR-0.6B') },
  ];
  const qwen3AsrModelOptions = computed<UiSelectOption[]>(() =>
    allQwen3AsrModelOptions
      .filter(option => allowedQwen3AsrModels.value.includes(String(option.value)))
      .map(option => ({
        ...option,
        disabled: selectedSettingsAsrCapability.value?.language_mode !== 'fixed'
          && !isModelLanguageCompatible(
            runtimeCapabilities.value?.asr_model_capabilities,
            String(option.value),
            localConfig.value.transcription.language,
          ),
      }))
  );
  const senseVoiceModelOptions = computed<UiSelectOption[]>(() =>
    allSenseVoiceModels
      .filter(model => allowedSenseVoiceModels.value.includes(model))
      .map(model => ({
        value: model,
        label: asrModelLabel(model),
        disabled: selectedSettingsAsrCapability.value?.language_mode !== 'fixed'
          && !isModelLanguageCompatible(
            runtimeCapabilities.value?.asr_model_capabilities,
            model,
            localConfig.value.transcription.language,
          ),
      }))
  );
  const parakeetModelOptions = computed<UiSelectOption[]>(() => {
    const allowed = allowedParakeetModels.value;
    const needsCpu = (model: string) => CPU_ONLY_PARAKEET_MODELS.includes(model)
      && !allowed.includes(model) && allowed.length > 0
      && allowedLocalAsrEngines.value.includes('parakeet-ctc-ja');
    return allParakeetModels
      .filter(model => allowed.includes(model) || needsCpu(model))
      .map(model => {
        const needsCpuBackend = needsCpu(model);
        const baseLabel = asrModelLabel(model);
        return {
          value: model,
          label: needsCpuBackend ? `${baseLabel} · 請先把 ASR 執行後端切到 CPU` : baseLabel,
          disabled: needsCpuBackend,
        };
      });
  });
  const qwen3DtypeOptions: UiSelectOption[] = [
    { value: 'bfloat16', label: 'BF16（建議，速度快、顯存較低）' },
    { value: 'float32', label: 'FP32（相容性高、顯存約兩倍）' },
  ];
  const asrComputeBackendOptions = computed<UiSelectOption[]>(() => {
    const profile = String(runtimeStatus.value?.profile || localConfig.value.runtime?.profile || 'cuda').toLowerCase();
    const gpuLabel = profile === 'rocm' ? 'ROCm GPU 原生 ASR' : 'CUDA GPU 原生 ASR';
    return [
      { value: 'auto', label: `自動（${profile === 'cpu' ? 'CPU' : profile.toUpperCase()}）` },
      { value: 'gpu', label: gpuLabel, disabled: profile === 'cpu' },
      { value: 'cpu', label: 'CPU · Sherpa-ONNX INT8' },
    ];
  });
  const runtimeDevicePolicyOptions: UiSelectOption[] = [
    { value: 'auto_discrete', label: 'Auto discrete GPU' },
    { value: 'auto_any', label: 'Auto any GPU' },
    { value: 'manual', label: 'Manual' },
    { value: 'cpu', label: 'CPU' },
  ];
  const fallbackTranscriptionLanguageOptions = ASR_LANGUAGE_OPTIONS;
  const runtimeStatus = computed(() => store.runtimeStatus);
  const asrComputeBackendLocked = computed(() => runtimeStatus.value?.profile === 'cpu');
  const effectiveAsrComputeBackend = computed(() => {
    const profile = runtimeStatus.value?.profile ?? localConfig.value.runtime?.profile;
    if (profile === 'cpu') return 'cpu';
    const requested = localConfig.value.transcription?.asr_compute_backend;
    if (requested === 'cpu' || requested === 'gpu') return requested;
    return runtimeStatus.value?.effective_asr_compute_backend ?? 'gpu';
  });
  const runtimeCapabilities = computed(() => {
    const runtime = runtimeStatus.value;
    if (!runtime) return null;
    if (effectiveAsrComputeBackend.value === runtime.effective_asr_compute_backend) {
      return runtime.asr_capabilities || runtime.capabilities;
    }
    return effectiveAsrComputeBackend.value === 'gpu' ? runtime.capabilities : null;
  });
  const isSherpaOnnxMode = computed(() => effectiveAsrComputeBackend.value === 'cpu');
  const effectiveRuntimeKind = computed(() => {
    if (isSherpaOnnxMode.value) return 'CPU';
    return String(runtimeStatus.value?.profile || localConfig.value.runtime?.profile || 'cuda').toUpperCase() === 'ROCM'
      ? 'ROCm'
      : 'CUDA';
  });
  const effectiveAsrRuntimeLabel = computed(() =>
    isSherpaOnnxMode.value ? 'CPU · Sherpa-ONNX INT8' : `${effectiveRuntimeKind.value} · GPU 原生 ASR`
  );
  const packageProfileLabel = computed(() => {
    const profile = String(runtimeStatus.value?.profile || localConfig.value.runtime?.profile || 'unknown').toLowerCase();
    if (profile === 'cuda') return 'CUDA 套件';
    if (profile === 'rocm') return 'ROCm 套件（Experimental）';
    if (profile === 'cpu') return 'CPU 套件';
    return profile.toUpperCase();
  });
  const cpuAsrRuntimeAvailable = computed(() => Boolean(runtimeStatus.value?.cpu_asr_runtime?.available));
  const selectedSettingsAsrModelId = computed<string>(() => {
    const transcription = localConfig.value.transcription;
    if (transcription.use_qwen3_asr) return transcription.qwen3_asr_model;
    if (transcription.use_sensevoice_asr) return transcription.sensevoice_model;
    if (transcription.use_nemo_asr) return transcription.nemo_asr_model;
    if (transcription.use_gemini_transcription_api) return transcription.gemini_transcription_model || DEFAULT_GEMINI_ASR_MODEL;
    return transcription.openai_transcription_model;
  });
  const selectedSettingsAsrCapability = computed(() =>
    runtimeCapabilities.value?.asr_model_capabilities?.find(
      (item) => item.model_id === selectedSettingsAsrModelId.value
    )
  );
  const transcriptionLanguageOptions = computed<UiSelectOption[]>(() => {
    const options = languageOptionsForModel(
      runtimeCapabilities.value?.asr_model_capabilities,
      selectedSettingsAsrModelId.value,
    );
    return options.length > 0 ? options : fallbackTranscriptionLanguageOptions;
  });
  const isTranscriptionLanguageLocked = computed(
    () => selectedSettingsAsrCapability.value?.language_mode === 'fixed'
  );
  const allowedLocalAsrEngines = computed<string[]>(() =>
    runtimeCapabilities.value?.local_asr_engines?.length
      ? runtimeCapabilities.value.local_asr_engines
      : LOCAL_ASR_ENGINES
  );
  const allowedRemoteAsrEngines = computed<readonly string[]>(() =>
    runtimeCapabilities.value?.remote_asr_engines?.length
      ? runtimeCapabilities.value.remote_asr_engines
      : REMOTE_ASR_ENGINES
  );
  const canUseQwen3Asr = computed(() => allowedLocalAsrEngines.value.includes('qwen3-asr'));
  const canUseSenseVoice = computed(() => allowedLocalAsrEngines.value.includes('sensevoice'));
  const canUseParakeet = computed(() => allowedLocalAsrEngines.value.includes('parakeet-ctc-ja'));
  const canUseOpenAiAsr = computed(() => allowedRemoteAsrEngines.value.includes('openai-api'));
  const canUseGeminiAsr = computed(() => allowedRemoteAsrEngines.value.includes('gemini-api'));
  const allowedQwen3AsrModels = computed<string[]>(() =>
    runtimeCapabilities.value?.qwen3_asr_model_ids?.length
      ? runtimeCapabilities.value.qwen3_asr_model_ids.filter(model => allQwenModels.includes(model))
      : allQwenModels
  );
  const allowedSenseVoiceModels = computed<string[]>(() =>
    runtimeCapabilities.value?.sensevoice_model_ids?.length
      ? runtimeCapabilities.value.sensevoice_model_ids
      : allSenseVoiceModels
  );
  const allowedParakeetModels = computed<string[]>(() =>
    runtimeCapabilities.value?.parakeet_model_ids?.length
      ? runtimeCapabilities.value.parakeet_model_ids.filter(model => allParakeetModels.includes(model) && (isSherpaOnnxMode.value || !CPU_ONLY_PARAKEET_MODELS.includes(model)))
      : allParakeetModels.filter(model => isSherpaOnnxMode.value || !CPU_ONLY_PARAKEET_MODELS.includes(model))
  );

  const runtimeSelection = computed(() => runtimeStatus.value?.selection || null);
  const selectedRuntimeDevice = computed(() => runtimeSelection.value?.device || null);
  const ignoredRuntimeDevices = computed(() => runtimeSelection.value?.ignored_devices || []);
  const runtimeStatusLabel = computed(() => {
    const status = runtimeStatus.value?.status || 'unknown';
    if (status === 'official') return 'Official';
    if (status === 'compatibility') return 'Compatibility';
    if (status === 'experimental') return 'Experimental';
    return status;
  });
  const runtimeDiagnosticNotice = computed(() => {
    const profile = runtimeStatus.value?.profile || localConfig.value?.runtime?.profile;
    if (profile !== 'rocm') return '';
    if (runtimeSelection.value?.kind === 'gpu') {
      return 'ROCm package/profile is selected. Export the Runtime diagnostics report on an AMD GPU machine and run an ASR sample to confirm HIP execution; package validation alone does not verify inference.';
    }
    return 'ROCm package/profile is selected, but no suitable AMD discrete GPU is selected on this machine. Package validation can still pass; ROCm GPU inference remains unverified until an AMD machine exports diagnostics and passes an ASR sample.';
  });

  function formatRuntimeMemory(memoryMb: number | null | undefined): string {
    if (!memoryMb) return 'unknown VRAM';
    if (memoryMb >= 1024) return `${(memoryMb / 1024).toFixed(1)} GB VRAM`;
    return `${memoryMb} MB VRAM`;
  }

  function runtimeDeviceLine(device: any): string {
    if (!device) return 'None';
    const integrated = device.is_integrated ? 'integrated' : 'discrete';
    const details = [formatRuntimeMemory(device.memory_mb), integrated];
    if (device.arch_name) details.push(device.arch_name);
    if (device.is_supported_by_torch === false) details.push('unsupported by torch');
    if (device.is_supported_by_torch === true) details.push('torch supported');
    if (device.is_supported_by_torch === null || device.is_supported_by_torch === undefined) details.push('torch support unknown');
    if (device.source === 'runtime_python') details.push('runtime probe');
    if (device.source === 'win32_video_controller') details.push('Windows estimate');
    return `${device.name} (${details.join(', ')})`;
  }

  function coerceAsrSettingsForRuntime() {
    const transcription = localConfig.value.transcription || {};
    Object.assign(transcription, migrateAsrSettings(
      transcription, effectiveAsrComputeBackend.value, runtimeStatus.value?.capabilities.parakeet_model_ids,
    ));
    if (!canUseQwen3Asr.value) {
      transcription.use_qwen3_asr = false;
    }
    if (!canUseSenseVoice.value) {
      transcription.use_sensevoice_asr = false;
    }
    if (!canUseParakeet.value) {
      transcription.use_nemo_asr = false;
    }
    if (!canUseOpenAiAsr.value) {
      transcription.use_openai_transcription_api = false;
    }
    if (!canUseGeminiAsr.value) {
      transcription.use_gemini_transcription_api = false;
    }
    transcription.gemini_transcription_model = (typeof transcription.gemini_transcription_model === 'string'
      && transcription.gemini_transcription_model.trim()) || DEFAULT_GEMINI_ASR_MODEL;
    if (!allowedQwen3AsrModels.value.includes(transcription.qwen3_asr_model)) {
      transcription.qwen3_asr_model = allowedQwen3AsrModels.value[0] || 'Qwen/Qwen3-ASR-0.6B';
    }
    if (!allowedSenseVoiceModels.value.includes(transcription.sensevoice_model)) {
      transcription.sensevoice_model = allowedSenseVoiceModels.value[0] || 'iic/SenseVoiceSmall';
    }
    if (!allowedParakeetModels.value.includes(transcription.nemo_asr_model)) {
      transcription.nemo_asr_model = allowedParakeetModels.value[0] || PARAKEET_V3_MODEL_ID;
    }
    if (transcription.use_nemo_asr && transcription.nemo_asr_model === 'oboroge0/Haas-ja-v1.0-onnx-quantized') transcription.language = 'ja';
    if (transcription.use_nemo_asr && COHERE_MODEL_IDS.includes(transcription.nemo_asr_model)) {
      transcription.language = coerceLanguageForModel(runtimeCapabilities.value?.asr_model_capabilities,
        transcription.nemo_asr_model, transcription.language);
    }
    if (Object.values(ASR_ENGINE_FLAGS).some(flag => transcription[flag])) {
      selectAsrEngine(getAsrEngine(transcription));
      return;
    }
    if (canUseQwen3Asr.value) selectAsrEngine('qwen3-asr');
    else if (canUseSenseVoice.value) selectAsrEngine('sensevoice');
    else if (canUseParakeet.value) selectAsrEngine('parakeet-ctc-ja');
    else if (canUseOpenAiAsr.value) selectAsrEngine('openai-api');
    else if (canUseGeminiAsr.value) selectAsrEngine('gemini-api');
  }

  function isAsrEngineSelected(engine: AsrEngine): boolean {
    return Boolean(localConfig.value.transcription?.[ASR_ENGINE_FLAGS[engine]]);
  }

  function selectAsrEngine(engine: AsrEngine) {
    const transcription = localConfig.value.transcription;
    for (const flag of Object.values(ASR_ENGINE_FLAGS)) {
      transcription[flag] = flag === ASR_ENGINE_FLAGS[engine];
    }
    transcription.backend = engine;
  }

  return {
    allQwenModels,
    allSenseVoiceModels,
    allParakeetModels,
    qwen3AsrModelOptions,
    senseVoiceModelOptions,
    parakeetModelOptions,
    qwen3DtypeOptions,
    asrComputeBackendOptions,
    runtimeDevicePolicyOptions,
    runtimeStatus,
    asrComputeBackendLocked,
    runtimeCapabilities,
    effectiveAsrComputeBackend,
    isSherpaOnnxMode,
    effectiveAsrRuntimeLabel,
    packageProfileLabel,
    cpuAsrRuntimeAvailable,
    selectedSettingsAsrModelId,
    transcriptionLanguageOptions,
    isTranscriptionLanguageLocked,
    canUseQwen3Asr,
    canUseSenseVoice,
    canUseParakeet,
    canUseOpenAiAsr,
    canUseGeminiAsr,
    allowedQwen3AsrModels,
    allowedSenseVoiceModels,
    allowedParakeetModels,
    runtimeSelection,
    selectedRuntimeDevice,
    ignoredRuntimeDevices,
    runtimeStatusLabel,
    runtimeDiagnosticNotice,
    runtimeDeviceLine,
    coerceAsrSettingsForRuntime,
    isAsrEngineSelected,
    selectAsrEngine,
  };
}
