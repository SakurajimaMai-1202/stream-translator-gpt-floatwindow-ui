// Run with: node tests/subtitle-stream-wiring-regression.cjs
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const ts = require('typescript');

const watchers = new WeakMap();
function ref(initial) {
  let value = initial;
  return {
    get value() { return value; },
    set value(next) {
      if (Object.is(value, next)) return;
      const previous = value;
      value = next;
      watchers.get(this)?.(next, previous);
    },
  };
}

function watch(source, callback) {
  watchers.set(source, callback);
}

function harness(overrides = {}) {
  const timers = new Map(), intervals = new Map(), sources = [], channels = [];
  let id = 0, task = null, scrolls = 0, now = 10000;
  class Source {
    listeners = {};
    constructor(url) { this.url = url; sources.push(this); }
    addEventListener(name, callback) { this.listeners[name] = callback; }
    close() { this.closed = true; }
    emit(name, data, lastEventId = '') { this.listeners[name]({ lastEventId, data: typeof data === 'string' ? data : JSON.stringify(data) }); }
  }
  const globals = {
    console: { log() {}, error() {} }, Date: class extends Date { static now() { return now; } }, Math,
    location: { protocol: 'https:', host: 'example.test:42' },
    fetch: async () => ({ json: async () => ({ success: !!task, task_id: task }) }),
    EventSource: Source,
    BroadcastChannel: class { constructor(name) { this.name = name; channels.push(this); } close() { this.closed = true; } },
    setTimeout: (fn, delay) => { timers.set(++id, { fn, delay }); return id; },
    clearTimeout: key => timers.delete(key),
    setInterval: (fn, delay) => { intervals.set(++id, { fn, delay }); return id; },
    clearInterval: key => intervals.delete(key),
  };
  function load(name) {
    const exports = {};
    const code = ts.transpileModule(fs.readFileSync(path.join(__dirname, '../src/composables', name + '.ts'), 'utf8'), {
      compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
    }).outputText;
    vm.runInNewContext(code, { ...globals, exports, require(name) {
      if (name === 'vue') return { ref, watch };
      if (name === './subtitleStreamLogic') return load('subtitleStreamLogic');
      throw new Error(`Unexpected import: ${name}`);
    } });
    return exports;
  }
  const stream = load('useSubtitleStream').useSubtitleStream({
    transport: 'sse', maxItems: () => 2, queueLatency: true,
    scrollDuringTyping: true, shouldScroll: () => true, scrollToBottom: () => scrolls++, ...overrides,
  });
  return { stream, sources, channels, timers, intervals, logic: load('subtitleStreamLogic'),
    setTask: value => { task = value; }, scrolls: () => scrolls,
    async retry(delay) {
      const [key, timer] = [...timers][0];
      assert.equal(timer.delay, delay); timers.delete(key); now += delay; await timer.fn();
    },
  };
}


(async () => {
  async function connect(options) {
    const h = harness(options);
    h.setTask('wiring');
    await h.stream.connect();
    h.emit = data => h.sources.at(-1).emit('subtitle', data);
    return h;
  }

  const cancelled = await connect();
  cancelled.emit({ segment_id: 'cancel', state: 'provisional', original: 'pending' });
  assert.equal(cancelled.stream.subtitles.value.length, 1);
  assert.equal(cancelled.stream.typingItemIds.value.length, 1);
  assert.equal(cancelled.intervals.size, 1);
  cancelled.emit({ segment_id: 'cancel', state: 'cancelled' });
  assert.equal(cancelled.stream.subtitles.value.length, 0);
  assert.equal(cancelled.stream.typingItemIds.value.length, 0);
  assert.equal(cancelled.intervals.size, 0);
  cancelled.stream.dispose();

  const retention = { minHoldMs: 800, maxHoldMs: 1200 };
  function overflow(h) {
    h.emit({ state: 'final', original: 'first line' });
    const first = h.stream.subtitles.value[0];
    const firstInterval = [...h.intervals.keys()][0];
    h.emit({ state: 'final', original: 'second line' });
    h.emit({ state: 'final', original: 'third line' });
    return { first, firstInterval };
  }

  const retained = await connect({ retention });
  const { first, firstInterval } = overflow(retained);
  assert.equal(retained.stream.subtitles.value.length, 3);
  assert.equal(retained.stream.subtitles.value[0], first);
  assert.ok(retained.intervals.has(firstInterval));
  assert.ok(retained.stream.typingItemIds.value.includes(first.id));
  assert.equal(retained.timers.size, 1);
  await retained.retry(1200);
  assert.deepEqual(Array.from(retained.stream.subtitles.value, line => line.original), ['second line', 'third line']);
  assert.ok(!retained.intervals.has(firstInterval));
  assert.ok(!retained.stream.typingItemIds.value.includes(first.id));
  assert.equal(retained.timers.size, 0);
  retained.stream.dispose();

  const disposed = await connect({ retention });
  overflow(disposed);
  assert.equal(disposed.timers.size, 1);
  disposed.stream.dispose();
  assert.equal(disposed.timers.size, 0);

  const reconnected = await connect({ retention });
  overflow(reconnected);
  assert.equal(reconnected.timers.size, 1);
  await reconnected.stream.connect();
  assert.equal(reconnected.timers.size, 1);
  reconnected.stream.dispose();
  assert.equal(reconnected.timers.size, 0);

  const legacy = await connect();
  const trimmed = overflow(legacy);
  assert.deepEqual(Array.from(legacy.stream.subtitles.value, line => line.original), ['second line', 'third line']);
  assert.ok(!legacy.intervals.has(trimmed.firstInterval));
  assert.ok(!legacy.stream.typingItemIds.value.includes(trimmed.first.id));
  assert.equal(legacy.timers.size, 0);
  legacy.stream.dispose();

  console.log('Subtitle stream wiring regression: cancellation, retention expiry, timer cleanup and legacy trimming passed');
})().catch(error => { console.error(error); process.exitCode = 1; });

