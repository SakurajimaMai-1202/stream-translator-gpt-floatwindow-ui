import type { AsrModelCapability } from '../services/api';
import type { UiSelectOption } from '../components/UiSelect.vue';

export const HAAS_MODEL_ID = 'third-intelligence/Haas-ja-v1.5';
const HAAS_V10_MODEL_ID = 'oboroge0/Haas-ja-v1.0-onnx-quantized';

export const COHERE_2B_MODEL_ID = 'CohereLabs/cohere-transcribe-2.0';
export const COHERE_NANO_MODEL_ID = 'CohereLabs/cohere-transcribe-2.0-nano';
export const COHERE_MODEL_IDS = [COHERE_2B_MODEL_ID, COHERE_NANO_MODEL_ID];

export const QWEN_ASR_MODELS = ['Qwen/Qwen3-ASR-1.7B', 'Qwen/Qwen3-ASR-0.6B'];
export const SENSEVOICE_MODEL_ID = 'iic/SenseVoiceSmall';
export const PARAKEET_V3_MODEL_ID = 'nvidia/parakeet-tdt-0.6b-v3';
export const LOCAL_ASR_ENGINES = ['qwen3-asr', 'sensevoice', 'parakeet-ctc-ja'];
export const REMOTE_ASR_ENGINES = ['openai-api', 'gemini-api'] as const;
export const DEFAULT_GEMINI_ASR_MODEL = 'gemini-transcribe-1';
export const GEMINI_ASR_MODELS = [DEFAULT_GEMINI_ASR_MODEL, 'gemini-3.5-transcribe'];
export const CPU_ONLY_PARAKEET_MODELS = [HAAS_MODEL_ID, ...COHERE_MODEL_IDS];

export const ASR_ENGINE_FLAGS = {
  'sensevoice': 'use_sensevoice_asr',
  'parakeet-ctc-ja': 'use_nemo_asr',
  'qwen3-asr': 'use_qwen3_asr',
  'openai-api': 'use_openai_transcription_api',
  'gemini-api': 'use_gemini_transcription_api',
} as const;
export type AsrEngine = keyof typeof ASR_ENGINE_FLAGS;
const ASR_ENGINE_IDS = Object.keys(ASR_ENGINE_FLAGS) as AsrEngine[];

function savedAsrEngine(saved: Record<string, unknown>): string {
  const normalize = (value: unknown) => String(value ?? '').trim().toLowerCase().replace(/_/g, '-');
  if (saved.transcription_engine) return normalize(saved.transcription_engine);
  if (saved.use_fun_asr === true) return 'fun-asr';
  const current = ASR_ENGINE_IDS.find(engine => saved[ASR_ENGINE_FLAGS[engine]] === true);
  if (current) return current;
  if (saved.use_simul_streaming === true) return saved.use_faster_whisper === true ? 'faster-whisper-simul' : 'simul-streaming';
  if (saved.use_faster_whisper === true) return 'faster-whisper';
  return normalize(saved.backend);
}

export function getAsrEngine(transcription: Record<string, unknown>): AsrEngine {
  const selected = savedAsrEngine(transcription);
  return ASR_ENGINE_IDS.find(engine => engine === selected) ?? 'qwen3-asr';
}

export function migrateAsrSettings(
  saved: Record<string, unknown>,
  computeBackend: 'cpu' | 'gpu',
  gpuParakeetModels: readonly string[] = [],
) {
  const migrated = { ...saved };
  const engine = savedAsrEngine(saved);
  const legacyHaas = saved.nemo_asr_model === HAAS_V10_MODEL_ID || saved.model === HAAS_V10_MODEL_ID;
  const legacyEngine = legacyHaas && ['nemo', 'parakeet'].includes(engine) ? 'parakeet-ctc-ja' : engine;
  if (saved.model === HAAS_V10_MODEL_ID) migrated.model = HAAS_MODEL_ID;
  const savedEngine = ASR_ENGINE_IDS.find(engine => engine === legacyEngine);
  delete migrated.transcription_engine;
  if (savedEngine) {
    migrated.backend = savedEngine;
    for (const engine of ASR_ENGINE_IDS) migrated[ASR_ENGINE_FLAGS[engine]] = engine === savedEngine;
  }
  const legacyFunAsr = ['fun-asr', 'fun-asr-nano', 'funasr', 'funasr-nano'].includes(legacyEngine);
  const legacyWhisper = ['faster-whisper', 'simul-streaming', 'faster-whisper-simul', 'simul-whisper'].includes(legacyEngine);
  const qwenModel = saved.qwen3_asr_model ?? (savedEngine === 'qwen3-asr' ? saved.model : undefined);
  if (savedEngine === 'qwen3-asr' && saved.use_qwen3_asr && qwenModel === QWEN_ASR_MODELS[1]) {
    migrated.qwen3_asr_model = qwenModel;
  }
  if (qwenModel === 'neosophie/Qwen3-ASR-1.7B-JA' || qwenModel === 'jaykwok/Qwen3-ASR-1.7B-JA-Anime-Galgame') {
    migrated.qwen3_asr_model = QWEN_ASR_MODELS[0];
  }
  const nemoModel = saved.nemo_asr_model ?? (savedEngine === 'parakeet-ctc-ja' ? saved.model : undefined);
  const legacyJapaneseParakeet = nemoModel === HAAS_V10_MODEL_ID
    || nemoModel === 'nvidia/parakeet-tdt_ctc-0.6b-ja' || nemoModel === 'grider-transwithai/parakeet-ctc-1.1b-ja';
  if (legacyJapaneseParakeet) {
    migrated.nemo_asr_model = computeBackend === 'cpu' ? HAAS_MODEL_ID : PARAKEET_V3_MODEL_ID;
    if (savedEngine === 'parakeet-ctc-ja' && computeBackend === 'cpu') {
      migrated.model = HAAS_MODEL_ID;
      migrated.language = 'ja';
    }
  } else if (nemoModel === 'nvidia/parakeet-tdt_ctc-1.1b') {
    migrated.nemo_asr_model = PARAKEET_V3_MODEL_ID;
    if (savedEngine === 'parakeet-ctc-ja' && computeBackend === 'gpu' && !gpuParakeetModels.includes(PARAKEET_V3_MODEL_ID)) {
      migrated.asr_compute_backend = 'cpu';
    }
  }
  const switchToQwen = legacyFunAsr || legacyWhisper
    || (legacyJapaneseParakeet && savedEngine === 'parakeet-ctc-ja' && computeBackend === 'gpu');
  if (switchToQwen) {
    for (const engine of ASR_ENGINE_IDS) migrated[ASR_ENGINE_FLAGS[engine]] = engine === 'qwen3-asr';
    migrated.backend = 'qwen3-asr';
    if (legacyJapaneseParakeet && savedEngine === 'parakeet-ctc-ja') migrated.model = QWEN_ASR_MODELS[0];
    migrated.qwen3_asr_model = legacyFunAsr ? QWEN_ASR_MODELS[1] : QWEN_ASR_MODELS[0];
  }
  for (const flag of ['use_faster_whisper', 'use_simul_streaming', 'use_fun_asr']) {
    if (flag in migrated) migrated[flag] = false;
  }
  return migrated;
}

const COHERE_LANGUAGES = ['ar', 'de', 'el', 'en', 'es', 'fr', 'it', 'ja', 'ko', 'nl', 'pl', 'pt', 'vi', 'zh'];

export const ASR_LANGUAGE_OPTIONS: UiSelectOption[] = [
  { value: 'auto', label: '自動偵測' },
  { value: 'zh-tw', label: '中文（繁體）' },
  { value: 'zh-cn', label: '中文（簡體）' },
  { value: 'yue', label: '粵語' },
  { value: 'en', label: '英文' },
  { value: 'ja', label: '日文' },
  { value: 'ko', label: '韓文' },
  { value: 'ar', label: '阿拉伯文' },
  { value: 'de', label: '德文' },
  { value: 'fr', label: '法文' },
  { value: 'es', label: '西班牙文' },
  { value: 'pt', label: '葡萄牙文' },
  { value: 'id', label: '印尼文' },
  { value: 'it', label: '義大利文' },
  { value: 'ru', label: '俄文' },
  { value: 'th', label: '泰文' },
  { value: 'vi', label: '越南文' },
  { value: 'tr', label: '土耳其文' },
  { value: 'hi', label: '印地文' },
  { value: 'ms', label: '馬來文' },
  { value: 'nl', label: '荷蘭文' },
  { value: 'sv', label: '瑞典文' },
  { value: 'da', label: '丹麥文' },
  { value: 'fi', label: '芬蘭文' },
  { value: 'pl', label: '波蘭文' },
  { value: 'cs', label: '捷克文' },
  { value: 'fil', label: '菲律賓文' },
  { value: 'fa', label: '波斯文' },
  { value: 'el', label: '希臘文' },
  { value: 'ro', label: '羅馬尼亞文' },
  { value: 'hu', label: '匈牙利文' },
  { value: 'mk', label: '馬其頓文' },
  { value: 'bg', label: '保加利亞文' },
  { value: 'hr', label: '克羅埃西亞文' },
  { value: 'et', label: '愛沙尼亞文' },
  { value: 'ga', label: '愛爾蘭文' },
  { value: 'lv', label: '拉脫維亞文' },
  { value: 'lt', label: '立陶宛文' },
  { value: 'mt', label: '馬爾他文' },
  { value: 'sk', label: '斯洛伐克文' },
  { value: 'sl', label: '斯洛維尼亞文' },
];

export function normalizeAsrLanguage(language: string | number | null | undefined): string {
  const normalized = String(language || 'auto').trim().toLowerCase();
  if (['zh-tw', 'zh-hant', 'zh-cn', 'zh-hans'].includes(normalized)) return 'zh';
  if (normalized === 'tl') return 'fil';
  return normalized || 'auto';
}

export function findAsrCapability(
  capabilities: AsrModelCapability[] | undefined,
  modelId: string,
): AsrModelCapability | undefined {
  return capabilities?.find((item) => item.model_id === modelId);
}

export function languageOptionsForModel(
  capabilities: AsrModelCapability[] | undefined,
  modelId: string,
): UiSelectOption[] {
  const capability = findAsrCapability(capabilities, modelId);
  const isCohere = COHERE_MODEL_IDS.includes(modelId);
  const languages = capability?.supported_languages ?? (isCohere ? COHERE_LANGUAGES : undefined);
  if (!languages) return ASR_LANGUAGE_OPTIONS;
  const allowed = new Set(languages);
  return ASR_LANGUAGE_OPTIONS.filter((option) => {
    if (option.value === 'auto') return !isCohere && capability?.language_mode !== 'fixed';
    return allowed.has(normalizeAsrLanguage(option.value));
  });
}

export function coerceLanguageForModel(
  capabilities: AsrModelCapability[] | undefined,
  modelId: string,
  language: string,
): string {
  const capability = findAsrCapability(capabilities, modelId);
  if (COHERE_MODEL_IDS.includes(modelId)) {
    const normalized = normalizeAsrLanguage(language);
    const primary = normalized.split(/[-_]/)[0];
    const languages = capability?.supported_languages ?? COHERE_LANGUAGES;
    if (!languages.includes(primary)) return capability?.default_language ?? 'ja';
    return primary === normalized ? language : primary;
  }
  if (capability?.language_mode === 'fixed') return capability.default_language;
  return language;
}

export function isModelLanguageCompatible(
  capabilities: AsrModelCapability[] | undefined,
  modelId: string,
  language: string,
): boolean {
  const capability = findAsrCapability(capabilities, modelId);
  const normalized = normalizeAsrLanguage(language);
  if (!capability || normalized === 'auto') return true;
  return capability.supported_languages.includes(normalized);
}
