const ASR_MODEL_DISPLAY = new Map<string, [label: string, description: string]>([
  ['tiny', ['Whisper Tiny（多語・最快）', '準確度最低，適合測試或低階顯卡']],
  ['base', ['Whisper Base（多語・很快）', '準確度偏低']],
  ['small', ['Whisper Small（多語・快）', '準確度普通']],
  ['medium', ['Whisper Medium（多語・均衡）', '速度與準確度折衷']],
  ['large-v2', ['Whisper Large v2（多語・高準確）', '舊版；v3 幻覺多時可改用']],
  ['large-v3', ['Whisper Large v3（多語・最準）', '最慢、準確度最高']],
  ['large-v3-turbo', ['Whisper Large v3 Turbo（多語・快又準）', '比 v3 快數倍，準確度接近']],
  ['Qwen/Qwen3-ASR-1.7B', ['Qwen3-ASR 1.7B（30 語・推薦）', 'GPU／CPU 皆可，內建標點']],
  ['Qwen/Qwen3-ASR-0.6B', ['Qwen3-ASR 0.6B（30 語・較快）', '比 1.7B 快，GPU／CPU 皆可']],
  ['jaykwok/Qwen3-ASR-1.7B-JA-Anime-Galgame', ['Qwen3-ASR 1.7B 動畫版（日文）', '動畫／Galgame 語音微調・僅 GPU']],
  ['iic/SenseVoiceSmall', ['SenseVoice Small（中粵英日韓）', '速度快，GPU／CPU 皆可，內建標點']],
  ['FunAudioLLM/Fun-ASR-Nano-2512', ['Fun-ASR Nano（中英日）', '標準三語版，GPU／CPU 皆可']],
  ['FunAudioLLM/Fun-ASR-MLT-Nano-2512', ['Fun-ASR Nano 多語（31 語）', '多語言版（MLT）・僅 GPU']],
  ['CohereLabs/cohere-transcribe-2.0', ['Cohere 2B（多語・CPU 高準確）', '約 2.1 GB；日文實測比 Haas 準確、噪音不出假字，不支援熱詞']],
  ['CohereLabs/cohere-transcribe-2.0-nano', ['Cohere Nano（多語・CPU 快速）', '約 0.5 GB；速度最快，日文準確度接近 Haas，不支援熱詞']],
  ['oboroge0/Haas-ja-v1.0-onnx-quantized', ['Haas（日文・CPU 首選）', 'MatMul INT8 高速版（僅 CPU），可搭日文標點補強']],
  ['nvidia/parakeet-tdt-0.6b-v3', ['Parakeet 0.6B v3（歐洲 25 語）', '僅 CPU，內建標點']],
  ['nvidia/parakeet-tdt_ctc-0.6b-ja', ['Parakeet 0.6B（日文）', 'GPU／CPU 皆可，可搭日文標點補強']],
  ['nvidia/parakeet-tdt_ctc-1.1b', ['Parakeet 1.1B（英文）', '僅 GPU，內建標點']],
  ['grider-transwithai/parakeet-ctc-1.1b-ja', ['Parakeet 1.1B（日文）', '社群微調・僅 GPU，可搭日文標點補強']],
]);

const ASR_ENGINE_LABELS = new Map<string, string>([
  ['faster-whisper', 'Faster-Whisper'],
  ['simul-streaming', 'SimulStreaming'],
  ['faster-whisper-simul', 'Faster-Whisper + SimulStreaming'],
  ['qwen3-asr', 'Qwen3-ASR'],
  ['sensevoice', 'SenseVoice'],
  ['fun-asr-nano', 'Fun-ASR'],
  ['parakeet-ctc-ja', 'Parakeet／Haas／Cohere'],
  ['openai-api', 'OpenAI API（雲端）'],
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
