import { ASR_LANGUAGE_OPTIONS, COHERE_2B_MODEL_ID, HAAS_MODEL_ID, normalizeAsrLanguage, PARAKEET_V3_MODEL_ID, SENSEVOICE_MODEL_ID } from './asrCapabilities';

// Keep aligned with backend/core/asr_model_capabilities.py PARAKEET_V3_LANGUAGES.
export const SIMPLE_V3_LANGUAGES = new Set('bg hr cs da nl en et fi fr de el hu it lv lt mt pl pt ro sk sl es sv ru uk'.split(' '));
export function simpleAsrModel(language: string): string | null {
  const normalized = normalizeAsrLanguage(language);
  if (normalized === 'zh') return SENSEVOICE_MODEL_ID;
  if (normalized === 'ja') return HAAS_MODEL_ID;
  if (normalized === 'ko') return COHERE_2B_MODEL_ID;
  return SIMPLE_V3_LANGUAGES.has(normalized) ? PARAKEET_V3_MODEL_ID : null;
}
export const simpleAsrLanguages = [
  ...ASR_LANGUAGE_OPTIONS.filter(option => simpleAsrModel(String(option.value))),
  { value: 'uk', label: '烏克蘭文' },
];
