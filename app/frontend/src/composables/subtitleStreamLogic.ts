import type { LatencyWindowSnapshot, SubtitleLatencyTrace } from '../services/api';
export type SubtitleState = 'provisional' | 'final' | 'cancelled';

export type SubtitleLine = {
  id: number;
  original: string;
  translated: string;
  displayOriginal: string;
  displayTranslated: string;
  timestamp: Date;
  timestamp_id?: string;
  asr_latency_ms?: number | null;
  llm_latency_ms?: number | null;
  translation_retry_ms?: number | null;
  translation_retry_count?: number;
  translation_status?: 'failed' | 'timeout' | null;
  translation_queue_latency_ms?: number | null;
  total_latency_ms?: number | null;
  latency_trace?: SubtitleLatencyTrace;
  latency_window?: LatencyWindowSnapshot;
  session_id?: string;
  segment_id?: string | number;
  revision?: number;
  state?: SubtitleState;
  speaker?: string | null;
  finalized_at?: number;
};


export function updateLine(lines: SubtitleLine[], data: any, broadcast: boolean, queue: boolean) {
  if (!data) return;
  const sessionId = typeof data.session_id === 'string' && data.session_id ? data.session_id : undefined;
  const segmentId = data.segment_id !== undefined && data.segment_id !== null && data.segment_id !== ''
    ? data.segment_id : undefined;
  const ts = broadcast ? data.backend_timestamp : data.timestamp || '';
  const existing = (segmentId !== undefined ? lines.find(line =>
    line.segment_id === segmentId && (!sessionId || !line.session_id || line.session_id === sessionId)
  ) : undefined) ?? (ts ? lines.find(line =>
    line.timestamp_id === ts && (!line.session_id || line.session_id === sessionId)
  ) : undefined);
  const incomingState: SubtitleState | undefined =
    data.state === 'provisional' || data.state === 'final' || data.state === 'cancelled' ? data.state : undefined;
  const incomingRevision = typeof data.revision === 'number' && Number.isFinite(data.revision)
    ? data.revision : undefined;

  if (existing?.session_id && sessionId && existing.session_id !== sessionId) return;
  if (existing?.revision !== undefined && incomingRevision !== undefined && incomingRevision < existing.revision) return;
  if (incomingState === 'cancelled') {
    if (existing?.state !== 'provisional') return;
    lines.splice(lines.indexOf(existing), 1);
    return { item: existing, replaced: true, removed: true };
  }
  if (existing?.state === 'final' && incomingState === 'provisional') return;

  // Timestamp-only legacy events are full snapshots.
  const partialUpdate = existing && (incomingState !== undefined || incomingRevision !== undefined ||
    segmentId !== undefined || sessionId !== undefined || data.speaker !== undefined ||
    existing.state !== undefined || existing.segment_id !== undefined ||
    existing.session_id !== undefined || existing.revision !== undefined);
  if (partialUpdate) {
    if (data.original === undefined && data.translated === undefined && data.speaker === undefined) return;
  } else if (!data.original && !data.translated) return;

  const original = existing && partialUpdate && data.original === undefined ? existing.original : data.original || '';
  const translated = existing && partialUpdate && data.translated === undefined ? existing.translated : data.translated || '';
  const state = incomingState ?? existing?.state;
  const nowMs = Date.now();
  const finalizedAt = state !== 'provisional' && (original || translated) &&
    (existing?.finalized_at === undefined || existing.state === 'provisional' ||
      original !== existing.original || translated !== existing.translated)
    ? (Number.isFinite(data.finalized_at) && data.finalized_at >= 0
      ? Math.min(data.finalized_at, nowMs) : nowMs)
    : undefined;
  const latency = {
    asr_latency_ms: data.asr_latency_ms ?? null, llm_latency_ms: data.llm_latency_ms ?? null,
    translation_retry_ms: data.translation_retry_ms ?? null,
    translation_retry_count: data.translation_retry_count ?? 0,
    translation_status: data.translation_status ?? null,
    total_latency_ms: data.total_latency_ms ?? null,
    latency_trace: data.latency_trace, latency_window: data.latency_window,
    ...(queue ? { translation_queue_latency_ms: data.translation_queue_latency_ms ?? null } : {}),
  };
  const fields = {
    original, translated,
    ...(sessionId !== undefined ? { session_id: sessionId } : {}),
    ...(segmentId !== undefined ? { segment_id: segmentId } : {}),
    ...(incomingRevision !== undefined ? { revision: incomingRevision } : {}),
    ...(incomingState !== undefined ? { state: incomingState } : {}),
    ...(data.speaker !== undefined ? { speaker: data.speaker } : {}),
    ...(finalizedAt !== undefined ? { finalized_at: finalizedAt } : {}),
    ...(partialUpdate ? Object.fromEntries(Object.entries(latency).filter(([key]) => data[key] !== undefined)) : latency),
    ...(broadcast ? { timestamp: new Date() } : {}),
  };
  if (existing) {
    Object.assign(existing, fields);
    return { item: existing, replaced: true };
  }
  const item = {
    id: Date.now() + Math.random(), displayOriginal: '', displayTranslated: '', ...fields,
    ...(broadcast ? { timestamp_id: ts || '' } : ts ? { timestamp_id: ts } : {}),
  } as SubtitleLine;
  lines.push(item);
  return { item, replaced: false };
}
export function trimLines(lines: SubtitleLine[], limit: number, all: boolean, remove: (id: number) => void) {
  while (lines.length > limit) {
    const item = lines.shift();
    if (item) remove(item.id);
    if (!all) break;
  }
}

export type RetentionOptions = {
  minHoldMs?: number;
  maxHoldMs?: number;
  msPerChar?: number;
  respectSingleLine?: boolean;
  maxExtraRetained?: number;
};

export function computeReadabilityHoldMs(line: SubtitleLine, options: RetentionOptions = {}): number {
  const { minHoldMs = 800, maxHoldMs = 1500, msPerChar = 45 } = options;
  const charCount = (line.translated || line.original || '').length;
  return Math.max(minHoldMs, Math.min(maxHoldMs, minHoldMs + charCount * msPerChar));
}

export function trimLinesWithRetention(
  lines: SubtitleLine[],
  limit: number,
  all: boolean,
  remove: (id: number) => void,
  nowMs = Date.now(),
  options: RetentionOptions = {},
): void {
  if (limit <= 1 && options.respectSingleLine !== false) {
    trimLines(lines, limit, all, remove);
    return;
  }

  const extra = Math.max(0, Math.floor(options.maxExtraRetained ?? 1));
  const keep = Math.max(1, limit);
  let overflow = lines.length - keep;
  // Only lines directly before the normal visible window qualify for retention.
  for (let index = 0; index < overflow;) {
    const item = lines[index];
    const elapsed = nowMs - (item.finalized_at ?? NaN);
    if (index >= overflow - extra && item.state !== 'provisional' && item.state !== 'cancelled' &&
      elapsed >= 0 && elapsed < computeReadabilityHoldMs(item, options)) {
      index++;
      continue;
    }
    lines.splice(index, 1);
    remove(item.id);
    if (!all) break;
    overflow--;
  }
}
