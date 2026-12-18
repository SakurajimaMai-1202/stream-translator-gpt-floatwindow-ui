// Run with: node tests/translation-sse-regression.cjs
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const ts = require('typescript');

const asrCapabilities = {};
const compilerOptions = { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 };
vm.runInNewContext(ts.transpileModule(
  fs.readFileSync(path.join(__dirname, '../src/utils/asrCapabilities.ts'), 'utf8'), { compilerOptions },
).outputText, { exports: asrCapabilities });

class MockEventSource {
  listeners = {};
  readyState = 1;
  addEventListener(type, callback) { this.listeners[type] = callback; }
  close() { this.readyState = 2; }
  emit(type, data) {
    const event = { data: JSON.stringify(data) };
    this.listeners[type]?.(event);
    if (type === 'error') this.onerror?.(event);
  }
  transportError() {
    const event = {};
    this.listeners.error?.(event);
    this.onerror?.(event);
  }
}

function createStore(offline = false) {
  const sources = [];
  const starts = [];
  const statusRequests = [];
  const code = ts.transpileModule(fs.readFileSync(path.join(__dirname, '../src/stores/translation.ts'), 'utf8'), {
    compilerOptions,
  }).outputText;
  const exports = {};
  vm.runInNewContext(code, {
    exports,
    require(name) {
      if (name === 'pinia') return { defineStore: (_name, setup) => setup };
      if (name === '../utils/asrCapabilities') return asrCapabilities;
      if (name === 'vue') return { ref: value => ({ value }), computed: get => ({ get value() { return get(); } }), watch: () => () => {} };
      if (name === '../services/api') return { translationApi: {
        async start(request) {
          starts.push(request);
          return { task_id: 'started' };
        },
        async getStatus() {
          statusRequests.push(true);
          if (offline) throw new Error('offline');
          return { tasks: [] };
        },
        createEventSource() {
          const source = new MockEventSource(); sources.push(source); return source;
        },
      } };
      throw new Error(`Unexpected import: ${name}`);
    },
    BroadcastChannel: class { postMessage() {} },
    console: { log() {}, error() {}, warn() {} },
    performance, setTimeout, clearTimeout,
    requestAnimationFrame: callback => callback(),
  });
  const store = exports.useTranslationStore();
  store.isRunning.value = true;
  store.asrReady.value = true;
  store.currentTaskId.value = 'first';
  store.currentUrl.value = 'https://example.test/live';
  store.connectEventSource('first');
  return { store, sources, starts, statusRequests };
}

{
  const { store, sources: [source] } = createStore();
  source.emit('error', { message: '目標程序已退出，請重新選擇。' });
  source.transportError();
  assert.equal(store.errorMessage.value, '目標程序已退出，請重新選擇。');
  assert.equal(store.isRunning.value, false);
  assert.equal(store.asrReady.value, false);
  assert.equal(store.currentTaskId.value, '');
  assert.equal(store.currentUrl.value, '');
  assert.equal(source.readyState, 2);
}

for (const status of ['completed', 'stopped', 'error']) {
  const { store, sources: [source] } = createStore();
  source.emit('subtitle', { original: '最後一句', translated: '最後一句翻譯' });
  source.emit('status', { status, message: '任務已結束', asr_ready: true });
  source.transportError();
  assert.equal(store.isRunning.value, false);
  assert.equal(store.asrReady.value, false);
  assert.equal(store.currentTaskId.value, '');
  assert.equal(store.currentUrl.value, '');
  assert.equal(store.subtitles.value.length, 1);
  assert.equal(store.subtitles.value[0].translated, '最後一句翻譯');
  assert.equal(store.errorMessage.value, status === 'error' ? '任務已結束' : '');
  assert.equal(source.readyState, 2);
}

{
  const { store, sources: [source], statusRequests } = createStore();
  source.readyState = 0;
  source.transportError();
  assert.equal(statusRequests.length, 1);
  assert.equal(source.readyState, 0);
  assert.equal(store.isRunning.value, true);
}

{
  const { store, sources } = createStore();
  store.connectEventSource('second');
  sources[0].transportError();
  assert.equal(store.isRunning.value, true);
  assert.equal(store.errorMessage.value, '');
  assert.equal(sources[1].readyState, 1);
}

{
  const { store, sources } = createStore();
  const slow = {
    asr_slow: { p95_ms: 1250, model: 'CohereLabs/cohere-transcribe-2.0', suggested_model: 'CohereLabs/cohere-transcribe-2.0-nano' },
  };
  sources[0].emit('status', slow);
  assert.match(store.asrSlowNotice.value, /約 1.3 秒.*Cohere Nano/);
  assert.equal(store.isRunning.value, true);
  assert.equal(store.asrReady.value, true);
  store.asrSlowNotice.value = '';
  sources[0].emit('status', slow);
  assert.equal(store.asrSlowNotice.value, '');
  store.disconnectEventSource();
  store.connectEventSource('first');
  sources[1].emit('status', slow);
  assert.equal(store.asrSlowNotice.value, '');
  store.connectEventSource('second');
  sources[2].emit('status', slow);
  assert.match(store.asrSlowNotice.value, /Cohere Nano/);
}

async function testLegacyStart() {
  const offline = createStore(true);
  offline.sources[0].readyState = 0;
  for (let attempt = 1; attempt <= 3; attempt++) {
    await offline.store.syncRunningState();
    assert.equal(offline.store.isRunning.value, attempt < 3);
  }
  assert.equal(offline.sources[0].readyState, 2);
  assert.ok(offline.store.errorMessage.value);

  const { store, starts } = createStore();
  store.config.value.transcription = { backend: 'simul_streaming', use_simul_streaming: true };
  await store.startTranslation('https://example.test/live');
  assert.equal(starts.length, 1);
  assert.equal(starts[0].transcription_engine, 'qwen3-asr');
  assert.equal(starts[0].model, 'Qwen/Qwen3-ASR-1.7B');
  assert.equal(starts[0].override_config.transcription.use_simul_streaming, false);
  assert.equal(store.errorMessage.value, '');
}

async function testStandaloneShareResume() {
  const html = fs.readFileSync(path.join(__dirname,
    '../../../stream-translator-gpt/stream_translator_gpt/assets/live_subtitles.html'), 'utf8');
  const script = html.match(/        async function connect\(\) \{[\s\S]+?\r?\n        \}/)[0];
  const urls = [];
  const rows = [];
  let endpoint = '/api/translation/stream/first?theme=dark';
  let statuses = 0;
  const page = {
    URL, window: { location: { href: 'http://localhost:8765/' } },
    EventSource: class extends MockEventSource {
      constructor(url) {
        super();
        urls.push(url);
      }
    },
    source: null, connectedEndpoint: '', lastEventId: '',
    closeSource() { page.source?.close(); },
    loadSettings() {}, applySettings() {}, scheduleReconnect() {},
    setStatus() { statuses++; },
    resetView() { rows.length = 0; },
    resolveEndpoint() { return endpoint; },
    subtitleEventToPayload(data) { return data; },
    pushOrUpdateSubtitle(data) { rows.push(data); },
  };
  vm.runInNewContext(script, page);
  await page.connect();
  page.source.listeners.subtitle({ data: '{"original":"first"}', lastEventId: '12' });
  page.source.onerror({});
  await page.connect();
  assert.equal(urls[1].searchParams.get('since'), '12');
  assert.equal(urls[1].searchParams.get('theme'), 'dark');
  assert.equal(rows.length, 1);
  const beforeGap = statuses;
  page.source.listeners.status({ data: '{"code":"replay_gap","missing":2}' });
  assert.equal(statuses, beforeGap);
  page.source.listeners.subtitle({ data: '{"original":"replayed"}', lastEventId: '15' });
  assert.equal(rows.length, 2);
  endpoint = '/api/translation/stream/second';
  await page.connect();
  assert.equal(urls[2].searchParams.has('since'), false);
  assert.equal(rows.length, 0);
}

testLegacyStart().then(testStandaloneShareResume)
  .then(() => console.log('SSE lifecycle, standalone resume, and ASR start regressions passed'))
  .catch(error => { console.error(error); process.exitCode = 1; });
