import { ref, watch, type Ref } from 'vue';
import {
  updateLine, trimLines, trimLinesWithRetention, computeReadabilityHoldMs,
  type SubtitleLine, type RetentionOptions,
} from './subtitleStreamLogic';
export interface SubtitleStreamOptions {
  transport: 'sse' | 'broadcast';
  maxItems: () => number;
  queueLatency: boolean;
  typingEffect?: Ref<boolean>;
  trimAll?: boolean;
  retention?: RetentionOptions;
  trimBeforeTyping?: boolean;
  scrollOnReplacement?: boolean;
  scrollDuringTyping?: boolean;
  shouldScroll: () => boolean;
  scrollToBottom: () => void;
}
export function useSubtitleStream(options: SubtitleStreamOptions) {
  const subtitles = ref<SubtitleLine[]>([]);
  const status = ref<'connecting' | 'connected' | 'waiting' | 'error'>('connecting');
  const isConnected = ref(false);
  const statusText = ref('連線中...');
  const scrollToBottom = options.scrollToBottom;
  const typingTimers = new Map<number, ReturnType<typeof setInterval>>();
  const typingItemIds = ref<number[]>([]);
  const TYPING_SPEED_MS = 18;
  const MAX_TYPING_DURATION_MS = 1800;

  function stopTyping(itemId: number) {
    const timer = typingTimers.get(itemId);
    if (timer) clearInterval(timer);
    typingTimers.delete(itemId);
    const index = typingItemIds.value.indexOf(itemId);
    if (index !== -1) typingItemIds.value.splice(index, 1);
  }

  function clearAllTypingTimers() {
    typingTimers.forEach(timer => clearInterval(timer));
    typingTimers.clear();
    typingItemIds.value = [];
  }

  function showFullText(item: SubtitleLine) {
    item.displayOriginal = item.original;
    item.displayTranslated = item.translated;
  }

  if (options.typingEffect) {
    watch(options.typingEffect, enabled => {
      if (enabled) return;
      clearAllTypingTimers();
      subtitles.value.forEach(showFullText);
      if (options.shouldScroll()) scrollToBottom();
    }, { flush: 'sync' });
  }

  function reconcileRenderedText(rendered: string, target: string): string {
    const renderedChars = Array.from(rendered);
    const targetChars = Array.from(target);
    let commonLength = 0;
    while (commonLength < renderedChars.length
      && commonLength < targetChars.length
      && renderedChars[commonLength] === targetChars[commonLength]) commonLength += 1;
    return targetChars.slice(0, commonLength).join('');
  }

  function hasPendingText(rendered: string, target: string): boolean {
    return Array.from(rendered).length < Array.from(target).length;
  }

  function startTyping(itemId: number) {
    const item = subtitles.value.find(sub => sub.id === itemId);
    if (!item) return;
    stopTyping(itemId);
    if (options.typingEffect?.value === false) {
      showFullText(item);
      return;
    }
    item.displayOriginal = reconcileRenderedText(item.displayOriginal, item.original);
    item.displayTranslated = reconcileRenderedText(item.displayTranslated, item.translated);
    const remaining = (Array.from(item.original).length - Array.from(item.displayOriginal).length)
      + (Array.from(item.translated).length - Array.from(item.displayTranslated).length);
    if (remaining <= 0) return;
    typingItemIds.value.push(itemId);
    const speed = Math.max(1, Math.min(TYPING_SPEED_MS, Math.floor(MAX_TYPING_DURATION_MS / remaining)));
    let ticks = 0;
    const timer = setInterval(() => {
      const target = subtitles.value.find(sub => sub.id === itemId);
      if (!target) { stopTyping(itemId); return; }
      let changed = false;
      const originalChars = Array.from(target.original);
      const translatedChars = Array.from(target.translated);
      const originalLength = Array.from(target.displayOriginal).length;
      const translatedLength = Array.from(target.displayTranslated).length;
      if (originalLength < originalChars.length) {
        target.displayOriginal = originalChars.slice(0, originalLength + 1).join('');
        changed = true;
      }
      if (translatedLength < translatedChars.length) {
        target.displayTranslated = translatedChars.slice(0, translatedLength + 1).join('');
        changed = true;
      }
      if (!changed) { stopTyping(itemId); return; }
      ticks += 1;
      if (ticks % 4 === 0 && options.scrollDuringTyping && options.shouldScroll()) scrollToBottom();
    }, speed);
    typingTimers.set(itemId, timer);
  }
  let resumeTask = '';
  let lastEventId = '';
  let sse: EventSource | null = null;
  let reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  let retentionTimer: ReturnType<typeof setTimeout> | null = null;

  let discoveryController: AbortController | null = null;
  let connectionGeneration = 0;
  let disposed = false;

  function closeSource() {
    const source = sse;
    sse = null;
    source?.close();
    isConnected.value = false;
  }

  function clearReconnectTimer() {
    if (reconnectTimer !== null) clearTimeout(reconnectTimer);
    reconnectTimer = null;
  }

  function clearRetentionTimer() {
    if (retentionTimer !== null) clearTimeout(retentionTimer);
    retentionTimer = null;
  }

  function scheduleRetentionTrim() {
    clearRetentionTimer();
    const retention = options.retention;
    if (disposed || !retention) return;

    const limit = options.maxItems();
    const overflow = subtitles.value.length - Math.max(retention.respectSingleLine === false ? 1 : 0, limit);
    const now = Date.now();
    let delay = Infinity;
    for (let index = 0; index < overflow; index++) {
      const line = subtitles.value[index];
      if (line.finalized_at === undefined) continue;
      const holdMs = computeReadabilityHoldMs(line, retention);
      delay = Math.min(delay, Math.max(1, holdMs - (now - line.finalized_at)));
    }
    if (delay === Infinity) return;

    retentionTimer = setTimeout(() => {
      retentionTimer = null;
      if (disposed || !options.retention) return;
      trimLinesWithRetention(subtitles.value, options.maxItems(), !!options.trimAll, stopTyping, Date.now(), options.retention);
      scheduleRetentionTrim();
    }, delay);
  }

  function getApiBase(): string {
    return `${location.protocol}//${location.host}`;
  }

  async function getActiveTaskId(signal?: AbortSignal): Promise<string | null> {
    try {
      const res = await fetch(`${getApiBase()}/api/translation/active-task`, { signal });
      const data = await res.json();
      return data.success ? data.task_id : null;
    } catch {
      return null;
    }
  }

  async function connect() {
    if (disposed) return;
    if (options.transport === 'broadcast') {
      if (!subtitleChannel) initSubtitleChannel();
      return;
    }

    const generation = ++connectionGeneration;
    clearReconnectTimer();
    closeSource();
    discoveryController?.abort();
    const controller = typeof AbortController === 'undefined' ? null : new AbortController();
    discoveryController = controller;
    status.value = 'connecting';
    statusText.value = '取得任務中...';

    const taskId = await getActiveTaskId(controller?.signal);
    if (disposed || generation !== connectionGeneration) return;
    discoveryController = null;
    if (!taskId) {
      status.value = 'waiting';
      statusText.value = '等待翻譯任務啟動...';
      reconnectTimer = setTimeout(connect, 5000);
      return;
    }

    statusText.value = '正在連線...';
    const url = `${getApiBase()}/api/translation/stream/${taskId}`;
    if (resumeTask !== taskId) {
      resumeTask = taskId;
      lastEventId = '';
    }
    const source = new EventSource(lastEventId ? url + '?since=' + encodeURIComponent(lastEventId) : url);
    sse = source;

    source.onopen = () => {
      if (sse !== source) return;
      isConnected.value = true;
      status.value = 'connected';
      statusText.value = '已連線';
    };

    source.addEventListener('subtitle', (e: MessageEvent) => {
      if (sse !== source) return;
      try {
        const data = JSON.parse(e.data);
        addOrUpdateSubtitle(data);
        lastEventId = e.lastEventId;
      } catch {}
    });

    source.addEventListener('status', (e: MessageEvent) => {
      if (sse !== source) return;
      try {
        const data = JSON.parse(e.data);
        if (data.status === 'completed' || data.status === 'error') {
          statusText.value = '任務已結束，重新連線中...';
          status.value = 'waiting';
          closeSource();
          reconnectTimer = setTimeout(connect, 3000);
        }
      } catch {}
    });

    source.onerror = () => {
      if (sse !== source) return;
      isConnected.value = false;
      status.value = 'error';
      statusText.value = '連線中斷，重連中...';
      // CONNECTING retries automatically with the Last-Event-ID header.
      if (source.readyState === 0) return;
      closeSource();
      reconnectTimer = setTimeout(connect, 3000);
    };
  }


  function addOrUpdateSubtitle(data: any) {
    const broadcast = options.transport === 'broadcast';
    if (broadcast && data && (data.original || data.translated)) console.log(`[BroadcastChannel] 收到新字幕:`, data);

    const result = updateLine(subtitles.value, data, broadcast, options.queueLatency);
    if (!result) return;
    if ('removed' in result && result.removed) {
      stopTyping(result.item.id);
      scheduleRetentionTrim();
      return;
    }
    const trim = () => {
      if (options.retention) {
        trimLinesWithRetention(subtitles.value, options.maxItems(), !!options.trimAll, stopTyping, Date.now(), options.retention);
        scheduleRetentionTrim();
      } else {
        trimLines(subtitles.value, options.maxItems(), !!options.trimAll, stopTyping);
      }
    };
    if (!result.replaced && options.trimBeforeTyping) trim();
    startTyping(result.item.id);
    if (result.replaced && !options.scrollOnReplacement) return;
    if (!options.trimBeforeTyping) trim();
    if (options.shouldScroll()) scrollToBottom();
  }
  let subtitleChannel: BroadcastChannel | null = null;
  function initSubtitleChannel() {
    try {
      subtitleChannel = new BroadcastChannel('subtitle-updates');
      subtitleChannel.onmessage = (event) => {
        if (!disposed) addOrUpdateSubtitle(event.data);
      };
      console.log('字幕 BroadcastChannel 已初始化');
    } catch (error) {
      console.error('字幕 BroadcastChannel 初始化失敗:', error);
    }
  }


  function dispose() {
    disposed = true;
    clearRetentionTimer();
    discoveryController?.abort();
    discoveryController = null;
    closeSource();
    clearReconnectTimer();
    subtitleChannel?.close();
    clearAllTypingTimers();
  }
  return { subtitles, status, isConnected, statusText, typingItemIds, hasPendingText, connect, dispose, clearAllTypingTimers };
}
