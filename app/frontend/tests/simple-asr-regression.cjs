// Run with: node tests/simple-asr-regression.cjs
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const ts = require('typescript');

function loadUtility(file, imports = {}) {
  const source = fs.readFileSync(path.join(__dirname, '../src/utils', file), 'utf8');
  const { outputText } = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  });
  const exports = {};
  vm.runInNewContext(outputText, {
    exports,
    require(name) {
      assert.ok(Object.hasOwn(imports, name), `Unexpected import: ${name}`);
      return imports[name];
    },
  });
  return exports;
}

const capabilities = loadUtility('asrCapabilities.ts');
const { migrateAsrSettings, getAsrEngine, languageOptionsForModel, CPU_ONLY_PARAKEET_MODELS } = capabilities;
const { simpleAsrModel, simpleAsrLanguages, SIMPLE_V3_LANGUAGES } = loadUtility('simpleAsr.ts', {
  './asrCapabilities': capabilities,
});
const { asrModelLabel } = loadUtility('asrModelLabels.ts', { './asrCapabilities': capabilities });

assert.deepEqual(Array.from(capabilities.GEMINI_ASR_MODELS), ['gemini-transcribe-1', 'gemini-3.5-transcribe']);
const sourceOf = file => fs.readFileSync(path.join(__dirname, '../src', file), 'utf8');
const labels = sourceOf('utils/asrModelLabels.ts');
assert.ok(labels.indexOf('gemini-transcribe-1') < labels.indexOf('gemini-3.5-transcribe'));
const settings = sourceOf('components/settings/TranscriptionSettingsTab.vue');
assert.match(settings, /測試 Gemini 轉錄/);
assert.match(settings, /translationApi\.testGeminiAsr\([\s\S]*?settings\.gemini_transcription_model[\s\S]*?settings\.google_api_key/);
assert.match(settings, /只有開啟「把正確寫法加入 ASR 提示詞」/);
assert.doesNotMatch(settings, /US\$0\.2/);
assert.match(sourceOf('services/api.ts'), /axios\.post\(.*\/asr\/gemini-test.*\{ model, key \}/);
const home = sourceOf('views/HomeView.vue');
const check = home.match(/if \((selectedTranscriptionEngine\.value === 'gemini-api'\s+&& [^{}]+?)\) \{\s+warnings\.push\(\{\s+level: 'error',\s+message: 'Gemini 雲端 ASR/);
assert.ok(check);
for (const [engine, dedicated, fallback, expected] of [
  ['gemini-api', ' ', '', true], ['gemini-api', 'masked', '', false],
  ['gemini-api', '', 'masked', false], ['openai-api', '', '', false],
]) {
  assert.equal(vm.runInNewContext(check[1], {
    selectedTranscriptionEngine: { value: engine },
    config: { transcription: { google_api_key: dedicated }, translation: { google_api_key: fallback } },
  }), expected);
}

const cohere2b = 'CohereLabs/cohere-transcribe-2.0';
const nano = 'CohereLabs/cohere-transcribe-2.0-nano';
const haas = 'third-intelligence/Haas-ja-v1.5';
const legacyHaas = 'oboroge0/Haas-ja-v1.0-onnx-quantized';
assert.equal(asrModelLabel(haas), 'Haas v1.5（日文・CPU）');
for (const field of ['model', 'nemo_asr_model']) {
  const saved = { transcription_engine: 'parakeet-ctc-ja', [field]: legacyHaas, language: 'en', asr_compute_backend: 'cpu' };
  const migrated = migrateAsrSettings(saved, 'cpu');
  assert.equal(migrated.backend, 'parakeet-ctc-ja');
  assert.equal(migrated.nemo_asr_model, haas);
  assert.equal(migrated.model, haas);
  assert.equal(migrated.language, 'ja');
  assert.equal(migrated.asr_compute_backend, 'cpu');
  assert.deepEqual(migrateAsrSettings(migrated, 'cpu'), migrated);
}
const parakeetV3 = 'nvidia/parakeet-tdt-0.6b-v3';
const qwen17 = 'Qwen/Qwen3-ASR-1.7B';
for (const backend of ['nemo', 'parakeet', 'parakeet-ctc-ja']) {
  const saved = { backend, nemo_asr_model: legacyHaas };
  const cpu = migrateAsrSettings(saved, 'cpu');
  assert.equal(cpu.backend, 'parakeet-ctc-ja');
  assert.equal(cpu.model, haas);
  assert.equal(cpu.language, 'ja');
  const gpu = migrateAsrSettings(saved, 'gpu');
  assert.equal(gpu.backend, 'qwen3-asr');
  assert.equal(gpu.qwen3_asr_model, qwen17);
  assert.equal(gpu.model, qwen17);
  assert.equal(gpu.nemo_asr_model, parakeetV3);
}
assert.equal(migrateAsrSettings({ nemo_asr_model: legacyHaas }, 'cpu').backend, undefined);
const stale = migrateAsrSettings({
  backend: 'qwen3-asr', model: qwen17, nemo_asr_model: legacyHaas, language: 'en',
}, 'cpu');
assert.equal(stale.backend, 'qwen3-asr');
assert.equal(stale.model, qwen17);
assert.equal(stale.nemo_asr_model, haas);
assert.equal(stale.language, 'en');
const qwen06 = 'Qwen/Qwen3-ASR-0.6B';

assert.equal(simpleAsrModel('ja'), cohere2b);
assert.equal(simpleAsrModel('ko'), cohere2b);
assert.equal(simpleAsrModel('zh'), 'iic/SenseVoiceSmall');
assert.equal(simpleAsrModel('zh-tw'), 'iic/SenseVoiceSmall');
assert.equal(simpleAsrModel('en'), parakeetV3);
assert.equal(simpleAsrModel('auto'), null);
assert.ok(simpleAsrLanguages.some(option => option.value === 'ko' && option.label === '韓文'));
assert.equal(SIMPLE_V3_LANGUAGES.size, 25);
for (const language of SIMPLE_V3_LANGUAGES) assert.equal(simpleAsrModel(language), parakeetV3);
assert.ok(CPU_ONLY_PARAKEET_MODELS.includes(nano));
assert.equal(asrModelLabel(nano), 'Cohere Nano（多語・CPU 快速）');
assert.deepEqual(languageOptionsForModel(undefined, nano), languageOptionsForModel(undefined, cohere2b));

for (const [saved, expected] of [
  [{ backend: 'qwen3-asr', use_sensevoice_asr: true }, 'sensevoice'],
  [{ backend: 'sensevoice', use_openai_transcription_api: true }, 'openai-api'],
  [{ backend: 'sensevoice', use_gemini_transcription_api: true }, 'gemini-api'],
  [{ backend: 'gemini-api' }, 'gemini-api'],
  [{ use_gemini_transcription_api: true, use_openai_transcription_api: true }, 'openai-api'],
  [{ use_gemini_transcription_api: true, use_qwen3_asr: true }, 'qwen3-asr'],
  [{ transcription_engine: 'gemini_api', use_openai_transcription_api: true }, 'gemini-api'],
  [{ backend: 'faster-whisper', use_qwen3_asr: true, qwen3_asr_model: qwen06 }, 'qwen3-asr'],
  [{ backend: 'faster-whisper', use_qwen3_asr: true, model: qwen06 }, 'qwen3-asr'],
  [{ use_openai_transcription_api: true, use_qwen3_asr: true }, 'qwen3-asr'],
  [{ transcription_engine: 'sensevoice', use_fun_asr: true }, 'sensevoice'],
]) {
  assert.equal(getAsrEngine(saved), expected);
  const migrated = migrateAsrSettings(saved, 'cpu');
  assert.equal(migrated.backend, expected);
  assert.equal(getAsrEngine(migrated), expected);
  for (const [engine, flag] of Object.entries(capabilities.ASR_ENGINE_FLAGS)) {
    assert.equal(migrated[flag], engine === expected);
  }
  if (saved.qwen3_asr_model || saved.model) assert.equal(migrated.qwen3_asr_model, qwen06);
}

for (const [legacy, expected] of [
  [{ backend: 'faster-whisper' }, qwen17],
  [{ backend: 'simul_streaming' }, qwen17],
  [{ use_faster_whisper: true, use_simul_streaming: true }, qwen17],
  [{ backend: 'fun-asr-nano' }, qwen06],
  [{ use_fun_asr: true }, qwen06],
]) {
  const migrated = migrateAsrSettings(Object.freeze(legacy), 'cpu');
  assert.equal(getAsrEngine(migrated), 'qwen3-asr');
  assert.equal(migrated.qwen3_asr_model, expected);
  assert.ok(!migrated.use_faster_whisper && !migrated.use_simul_streaming && !migrated.use_fun_asr);
  assert.deepEqual(migrateAsrSettings(migrated, 'cpu'), migrated);
}

for (const legacy of ['nvidia/parakeet-tdt_ctc-0.6b-ja', 'grider-transwithai/parakeet-ctc-1.1b-ja']) {
  const saved = { use_nemo_asr: true, nemo_asr_model: legacy, language: 'auto' };
  const cpu = migrateAsrSettings(saved, 'cpu');
  assert.equal(getAsrEngine(cpu), 'parakeet-ctc-ja');
  assert.equal(cpu.nemo_asr_model, haas);
  assert.equal(cpu.language, 'ja');
  const gpu = migrateAsrSettings(saved, 'gpu');
  assert.equal(getAsrEngine(gpu), 'qwen3-asr');
  assert.equal(gpu.qwen3_asr_model, qwen17);
  assert.equal(gpu.use_nemo_asr, false);
}

assert.equal(migrateAsrSettings({ nemo_asr_model: 'nvidia/parakeet-tdt_ctc-1.1b' }, 'gpu').nemo_asr_model, parakeetV3);
const legacyEnglish = { backend: 'parakeet-ctc-ja', nemo_asr_model: 'nvidia/parakeet-tdt_ctc-1.1b', asr_compute_backend: 'gpu' };
const migratedEnglish = migrateAsrSettings(legacyEnglish, 'gpu');
assert.equal(getAsrEngine(migratedEnglish), 'parakeet-ctc-ja');
assert.equal(migratedEnglish.nemo_asr_model, parakeetV3);
assert.equal(migratedEnglish.asr_compute_backend, 'cpu');
assert.equal(migrateAsrSettings(legacyEnglish, 'gpu', [parakeetV3]).asr_compute_backend, 'gpu');
for (const legacy of ['neosophie/Qwen3-ASR-1.7B-JA', 'jaykwok/Qwen3-ASR-1.7B-JA-Anime-Galgame']) {
  assert.equal(migrateAsrSettings({ qwen3_asr_model: legacy }, 'gpu').qwen3_asr_model, qwen17);
}
for (const model of [haas, nano, 'unknown']) {
  assert.equal(migrateAsrSettings({ use_nemo_asr: true, nemo_asr_model: model }, 'cpu').nemo_asr_model, model);
}
assert.equal(getAsrEngine(migrateAsrSettings({ use_openai_transcription_api: true }, 'gpu')), 'openai-api');
assert.equal(asrModelLabel('jaykwok/Qwen3-ASR-1.7B-JA-Anime-Galgame'), 'jaykwok/Qwen3-ASR-1.7B-JA-Anime-Galgame');
assert.equal(asrModelLabel('FunAudioLLM/Fun-ASR-Nano-2512'), 'FunAudioLLM/Fun-ASR-Nano-2512');

console.log('Simple ASR mapping and saved settings migration passed');
