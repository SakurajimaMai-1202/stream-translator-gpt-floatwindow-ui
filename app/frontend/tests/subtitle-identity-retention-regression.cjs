// Run with: node tests/subtitle-identity-retention-regression.cjs
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const ts = require('typescript');

const exportsFromLogic = {};
let now = 1000;
class TestDate extends Date {
  static now() { return now; }
}
const code = ts.transpileModule(
  fs.readFileSync(path.join(__dirname, '../src/composables/subtitleStreamLogic.ts'), 'utf8'),
  { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 } },
).outputText;
vm.runInNewContext(code, { exports: exportsFromLogic, Date: TestDate });
const { updateLine, trimLines, computeReadabilityHoldMs, trimLinesWithRetention } = exportsFromLogic;

for (const broadcast of [false, true]) {
  const lines = [];
  const identity = broadcast ? { backend_timestamp: 'legacy' } : { timestamp: 'legacy' };
  const update = data => updateLine(lines, { ...identity, ...data }, broadcast, true);
  const { item } = update({ original: 'first', translation_queue_latency_ms: 10 });
  assert.equal(update({ translated: 'second' }).item, item);
  assert.equal(item.original, '');
  assert.equal(item.translated, 'second');
  assert.equal(item.translation_queue_latency_ms, null);
  assert.equal(item.finalized_at, now);
  assert.equal(update({ translated: '' }), undefined);
}

{
  const lines = [];
  const update = data => updateLine(lines, data, false, true);
  const identity = { session_id: 'session-a', segment_id: 0 };
  const { item } = update({ ...identity, timestamp: 'first', original: 'draft', state: 'provisional', revision: 1 });
  assert.equal(item.finalized_at, undefined);
  assert.equal(update({
    ...identity, timestamp: 'second', translated: 'ready', state: 'final', revision: 2,
    finalized_at: 900, asr_latency_ms: 12,
  }).item, item);
  assert.equal(lines.length, 1);
  assert.equal(item.state, 'final');
  assert.equal(item.original, 'draft');
  assert.equal(item.finalized_at, 900);

  assert.equal(update({ ...identity, state: 'provisional', revision: 3, original: 'late' }), undefined);
  assert.equal(update({ ...identity, state: 'final', revision: 1, original: 'stale' }), undefined);
  now = 1200;
  assert.equal(update({ segment_id: 0, speaker: 'S2', revision: Infinity, state: 'unknown' }).item, item);
  assert.equal(item.speaker, 'S2');
  assert.equal(item.original, 'draft');
  assert.equal(item.translated, 'ready');
  assert.equal(item.asr_latency_ms, 12);
  assert.equal(item.revision, 2);
  assert.equal(item.state, 'final');
  assert.equal(item.finalized_at, 900);
  assert.equal(update({ ...identity, speaker: null }).item.speaker, null);
  assert.equal(update({ ...identity, original: '', revision: 3 }).item.original, '');
  assert.equal(item.finalized_at, now);

  const draft = update({ ...identity, segment_id: 1, timestamp: 'draft', state: 'provisional', revision: 2, original: 'pending' }).item;
  assert.equal(update({ session_id: 'session-b', timestamp: 'draft', state: 'cancelled' }), undefined);
  assert.equal(update({ ...identity, segment_id: 1, state: 'cancelled', revision: 1 }), undefined);
  assert.ok(lines.includes(draft));
  const cancellation = update({ ...identity, segment_id: 1, state: 'cancelled', revision: 2 });
  assert.equal(cancellation.item, draft);
  assert.equal(cancellation.replaced, true);
  assert.equal(cancellation.removed, true);
  assert.equal(update({ ...identity, state: 'cancelled' }), undefined);
  assert.equal(update({ ...identity, segment_id: 1, state: 'cancelled' }), undefined);
  assert.deepEqual(lines, [item]);
}

for (const broadcast of [false, true]) {
  const lines = [];
  const timestamp = broadcast ? { backend_timestamp: 'shared' } : { timestamp: 'shared' };
  const update = data => updateLine(lines, { ...timestamp, ...data }, broadcast, true);
  const first = update({ session_id: 'session-a', segment_id: 0, original: 'first' }).item;
  const second = update({ session_id: 'session-b', segment_id: 0, original: 'second' });
  assert.equal(second.replaced, false);
  assert.equal(update({ session_id: 'session-b', translated: 'ready' }).item, second.item);
  assert.equal(first.original, 'first');
  assert.equal(first.translated, '');
  assert.deepEqual(lines, [first, second.item]);
}

for (const finalized_at of [NaN, Infinity, -Infinity, -1, now + 5000]) {
  const { item } = updateLine([], { original: 'ready', state: 'final', finalized_at }, false, true);
  assert.equal(item.finalized_at, now);
}

const caption = (id, overrides = {}) => ({
  id, original: 'original', translated: 'x', state: 'final', finalized_at: 1000, ...overrides,
});
assert.equal(computeReadabilityHoldMs(caption(1)), 845);
assert.equal(computeReadabilityHoldMs(caption(1, { original: '', translated: '' })), 800);
assert.equal(computeReadabilityHoldMs(caption(1, { translated: '', original: 'x'.repeat(30) })), 1500);
assert.equal(computeReadabilityHoldMs(caption(1), { minHoldMs: 50, maxHoldMs: 100, msPerChar: 5 }), 55);

{
  const lines = [caption(1), caption(2), caption(3), caption(4)];
  const removed = [];
  const remove = id => removed.push(id);
  trimLinesWithRetention(lines, 2, true, remove, 1844);
  assert.deepEqual(lines.map(line => line.id), [2, 3, 4]);
  assert.deepEqual(removed, [1]);
  trimLinesWithRetention(lines, 2, true, remove, 1845);
  assert.deepEqual(lines.map(line => line.id), [3, 4]);
  assert.deepEqual(removed, [1, 2]);
  trimLinesWithRetention(lines, 1, true, remove, 1000);
  assert.deepEqual(lines.map(line => line.id), [4]);
  assert.deepEqual(removed, [1, 2, 3]);
}

{
  const lines = [caption(1), caption(2, { state: 'provisional' }), caption(3)];
  const removed = [];
  const remove = id => removed.push(id);
  trimLinesWithRetention(lines, 1, true, remove, 1000, { respectSingleLine: false });
  assert.deepEqual(lines.map(line => line.id), [3]);
  assert.deepEqual(removed, [1, 2]);
  lines.unshift(caption(4, { state: undefined }));
  trimLinesWithRetention(lines, 1, true, remove, 1000, { respectSingleLine: false });
  assert.deepEqual(lines.map(line => line.id), [4, 3]);
  trimLinesWithRetention(lines, 1, true, remove, 1000, { respectSingleLine: false, maxExtraRetained: 0 });
  assert.deepEqual(lines.map(line => line.id), [3]);
}

{
  const lines = [caption(1), caption(2), caption(3), caption(4)];
  const removed = [];
  trimLines(lines, 1, false, id => removed.push(id));
  assert.deepEqual(lines.map(line => line.id), [2, 3, 4]);
  trimLines(lines, 1, true, id => removed.push(id));
  assert.deepEqual(lines.map(line => line.id), [4]);
  assert.deepEqual(removed, [1, 2, 3]);
}

{
  const lines = [caption(1, { finalized_at: 1001 }), caption(2), caption(3)];
  const removed = [];
  trimLinesWithRetention(lines, 2, true, id => removed.push(id), 1000);
  assert.deepEqual(lines.map(line => line.id), [2, 3]);
  assert.deepEqual(removed, [1]);
}

console.log('Subtitle identity and retention regression passed');
