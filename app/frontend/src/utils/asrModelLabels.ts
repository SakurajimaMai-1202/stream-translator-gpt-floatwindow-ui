import { HAAS_MODEL_ID } from './asrCapabilities';

const ASR_MODEL_DISPLAY = new Map<string, [label: string, description: string]>([
  ['gemini-transcribe-1', ['Gemini Transcribe 1（建議）', '']],
  ['gemini-3.5-transcribe', ['Gemini 3.5 Transcribe（上一代）', '']],
  ['Qwen/Qwen3-ASR-1.7B', ['Qwen3-ASR 1.7B（30 語・推薦）', 'GPU／CPU 皆可，內建標點']],
  ['Qwen/Qwen3-ASR-0.6B', ['Qwen3-ASR 0.6B（30 語・較快）', '比 1.7B 快，GPU／CPU 皆可']],
  ['iic/SenseVoiceSmall', ['SenseVoice Small（中粵英日韓）', '速度快，GPU／CPU 皆可，內建標點']],
  ['CohereLabs/cohere-transcribe-2.0', ['Cohere 2B（多語・CPU 高準確）', '約 2.1 GB；日文準確度與 Haas v1.5 相近、噪音不出假字，不支援熱詞']],
  ['CohereLabs/cohere-transcribe-2.0-nano', ['Cohere Nano（多語・CPU 快速）', '約 0.5 GB；速度最快、記憶體最省，日文準確度略低於 Cohere 2B 與 Haas v1.5，不支援熱詞']],
  [HAAS_MODEL_ID, ['Haas v1.5（日文・CPU）', '約 0.9 GB；MatMul INT8，僅 CPU，內建標點']],
  ['nvidia/parakeet-tdt-0.6b-v3', ['Parakeet 0.6B v3（歐洲 25 語）', 'CPU；CUDA 為實驗性，內建標點']],
]);

const ASR_ENGINE_LABELS = new Map<string, string>([
  ['qwen3-asr', 'Qwen3-ASR'],
  ['sensevoice', 'SenseVoice'],
  ['parakeet-ctc-ja', 'Parakeet／Haas／Cohere'],
  ['openai-api', 'OpenAI API（雲端）'],
  ['gemini-api', 'Gemini 雲端 ASR'],
]);

export function asrModelLabel(modelId: string): string {
  return ASR_MODEL_DISPLAY.get(modelId)?.[0] ?? modelId;
}

export function asrModelDescription(modelId: string): string {
  return ASR_MODEL_DISPLAY.get(modelId)?.[1] ?? '';
}

export function asrEngineLabel(engineId: string): string {
  return ASR_ENGINE_LABELS.get(engineId) ?? engineId;
}
