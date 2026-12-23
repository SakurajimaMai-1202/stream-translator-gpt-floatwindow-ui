import collections
import math
import os
import queue
import warnings
import time

import numpy as np

from .common import ObservableTaskQueue, AudioSourceQueue, AUDIO_STREAM_GAP, LatestPartialSlot, LatencyTrace, PartialASRJob, TranslationTask, SAMPLE_RATE, FRAME_DURATION, LoopWorkerBase, WARNING
from .torch_setup import disable_nnpack

try:
    import torch
except ImportError:
    torch = None

if torch is not None:
    disable_nnpack(torch)
warnings.filterwarnings('ignore')

FIRERED_FRAME_LENGTH = 160
ADAPTIVE_TAIL_SAMPLES = int(0.048 * SAMPLE_RATE)


def _init_jit_model(model_path: str, device=None):
    if torch is None:
        raise RuntimeError('Silero VAD requires PyTorch, which is not included in the CPU sherpa-onnx runtime.')
    device = device or torch.device('cpu')
    torch.set_grad_enabled(False)
    # Silero VAD 是極小的模型，限制 CPU 執行緒數可大幅降低 CPU 占用
    # 預設 PyTorch 會用所有核心（32 執行緒），造成每次推理時全核短暫爆衝
    torch.set_num_threads(1)
    try:
        torch.set_num_interop_threads(1)
    except RuntimeError:
        pass  # 已有其他模組先初始化 PyTorch，此呼叫只能在初始化前執行
    model = torch.jit.load(model_path, map_location=device)
    model.eval()
    return model


class SileroVADAdapter:

    def __init__(self):
        current_dir = os.path.dirname(__file__)
        # Current silero-vad version: v6
        self.model = _init_jit_model(os.path.join(current_dir, 'silero_vad.jit'))
        self.reset_states()

    def get_speech_prob(self, audio: np.array):
        if not torch.is_tensor(audio):
            try:
                audio = torch.Tensor(audio)
            except Exception as e:
                raise TypeError('Audio cannot be casted to tensor. Cast it manually') from e
        return self.model(audio, SAMPLE_RATE).item()

    def reset_states(self):
        self.model.reset_states()


class FireRedVADAdapter:

    def __init__(self, threshold: float, model_path: str | None = None, native_options: dict | None = None):
        try:
            from omnivad import OmniStreamVAD
        except ImportError as e:
            raise RuntimeError(
                'FireRedVAD backend requires OmniVAD. Install it with: '
                'pip install stream-translator-gpt[firered_vad]') from e

        model_path = model_path.strip() if isinstance(model_path, str) else model_path
        if model_path == '' or model_path == 'auto':
            model_path = None
        model_options = dict(native_options or {})
        self.model = OmniStreamVAD(model_path=model_path, threshold=threshold, **model_options)
        self._idle_zero_samples = 0
        self._in_speech = False
        self.audio_buffer = np.array([], dtype=np.float32)
        self.last_speech_prob = 0.0

    def get_speech_prob(self, audio: np.array):
        audio = np.asarray(audio, dtype=np.float32).flatten()
        if len(audio) == 0:
            return self.last_speech_prob

        audio = np.clip(audio, -1.0, 1.0)
        self.audio_buffer = np.concatenate((self.audio_buffer, audio))
        probs = []
        while len(self.audio_buffer) >= FIRERED_FRAME_LENGTH:
            chunk = np.ascontiguousarray(self.audio_buffer[:FIRERED_FRAME_LENGTH], dtype=np.float32)
            self.audio_buffer = self.audio_buffer[FIRERED_FRAME_LENGTH:]
            result = self.model.process(chunk)
            if result is not None:
                probs.append(float(getattr(result, 'smoothed_prob', getattr(result, 'confidence', 0.0))))

        if probs:
            self.last_speech_prob = max(probs)
        return self.last_speech_prob

    def process_native_events(self, audio: np.array):
        """Return each complete 10 ms frame with its native START/END result."""
        audio = np.asarray(audio, dtype=np.float32).reshape(-1)
        if not audio.size:
            return []
        # Own retained samples even when capture reuses its input buffer.
        samples = np.clip(audio, -1.0, 1.0)
        if self.audio_buffer.size:
            samples = np.concatenate((self.audio_buffer, samples))
        complete = samples.size - samples.size % FIRERED_FRAME_LENGTH
        self.audio_buffer = samples[complete:].copy()
        frames = []
        for chunk in samples[:complete].reshape(-1, FIRERED_FRAME_LENGTH):
            # Never gate quiet speech. Only skip inference after one full second
            # of digital silence outside speech. Keep the clock and pre-roll.
            if self._in_speech or np.count_nonzero(chunk):
                self._idle_zero_samples = 0
            elif self._idle_zero_samples >= SAMPLE_RATE:
                frames.append((chunk, None))
                continue
            else:
                self._idle_zero_samples += FIRERED_FRAME_LENGTH
            event = self.model.process(chunk)
            if event is not None:
                if event.is_speech_start or event.is_speech:
                    self._in_speech = True
                    self._idle_zero_samples = 0
                if event.is_speech_end:
                    self._in_speech = False
            frames.append((chunk, event))
        return frames

    def take_pending_audio(self):
        pending = self.audio_buffer
        self.audio_buffer = np.array([], dtype=np.float32)
        return pending

    def reset_states(self):
        self.model.reset()
        self._idle_zero_samples = 0
        self._in_speech = False
        self.audio_buffer = np.array([], dtype=np.float32)
        self.last_speech_prob = 0.0


def create_vad_adapter(vad_backend: str, vad_threshold: float, firered_vad_model_path: str | None = None,
                       native_options: dict | None = None):
    vad_backend = (vad_backend or 'firered').strip().lower()
    if vad_backend == 'silero':
        if torch is None:
            print(f'{WARNING}Silero VAD is unavailable without PyTorch; using CPU FireRed VAD instead.')
            return FireRedVADAdapter(threshold=vad_threshold, model_path=firered_vad_model_path,
                                     native_options=native_options)
        return SileroVADAdapter()
    if vad_backend == 'firered':
        return FireRedVADAdapter(threshold=vad_threshold, model_path=firered_vad_model_path,
                                 native_options=native_options)
    raise ValueError(f'Unsupported VAD backend: {vad_backend}')


def _get_neg_threshold(threshold: float):
    if threshold < 0.5:
        return threshold * 0.7
    else:
        return threshold - 0.15


def _get_dynamic_no_speech_threshold(audio_length: float, initial_threshold: float, target_audio_length: float):
    # Inverse Logistic Decay Function
    try:
        dynamic_threshold = initial_threshold / (1 + math.exp(1.0 * (audio_length - target_audio_length)))
    except OverflowError:
        dynamic_threshold = 0.0
    dynamic_threshold = max(0, min(initial_threshold, dynamic_threshold))
    return dynamic_threshold


class AudioSlicer(LoopWorkerBase):
    # Keep partial instances on the legacy path until adaptive cutting is configured.
    _adaptive_start = None
    _adaptive_cut = False
    _adaptive_depth_db = 12
    _recent_native = None
    _native_active = False
    _native_buffer_samples = None
    _partial_slot = None
    _early_partial_trigger_samples = 0
    _early_partial_interval_samples = 0
    _early_partial_max_updates = 5
    _active_segment_id = None
    _early_partial_count = 0
    _next_early_partial_samples = 0
    _active_speech_samples = 0
    _on_partial_cancel = None

    def __init__(self, min_audio_length: float, max_audio_length: float, target_audio_length: float,
                 continuous_no_speech_threshold: float, dynamic_no_speech_threshold: bool,
                 prefix_retention_length: float, vad_threshold: float, dynamic_vad_threshold: bool,
                 disable_vad: bool = False, vad_every_n_frames: int = 1,
                 vad_backend: str = 'firered', firered_vad_model_path: str | None = None,
                 slicing_mode: str = 'omnivad_native', omnivad_smooth_window_size: int = 5,
                 omnivad_pad_start_frame: int = 5, omnivad_min_speech_frame: int = 8,
                 omnivad_max_speech_frame: int = 2000, omnivad_min_silence_frame: int = 20,
                 omnivad_threshold: float = 0.35,
                 native_short_segment_target: float = 0.0,
                 native_short_segment_wait: float = 0.35,
                 preprocessor=None,
                 omnivad_adaptive_cut_enabled: bool = False,
                 omnivad_adaptive_cut_max_audio_length: float = 14,
                 omnivad_adaptive_cut_depth_db: float = 12,
                 native_silence_vad_reset_s: float = 4.0,
                 partial_slot: LatestPartialSlot | None = None,
                 early_partial_trigger_s: float = 0.0,
                 early_partial_interval_s: float = 2.5,
                 early_partial_max_updates: int = 5,
                 on_partial_cancel=None):
        self.preprocessor = preprocessor
        self.min_audio_length = min_audio_length
        self.max_audio_length = max_audio_length
        self.prefix_retention_count = max(0, round(prefix_retention_length / FRAME_DURATION))
        self.target_audio_length = target_audio_length
        self.dynamic_no_speech_threshold = dynamic_no_speech_threshold
        if self.dynamic_no_speech_threshold:
            self.initial_no_speech_threshold = continuous_no_speech_threshold * 2
        else:
            self.static_no_speech_threshold = continuous_no_speech_threshold
        self.audio_buffer = []
        self._speech_sq_sum = 0.0
        self._speech_sample_count = 0
        self.prefix_audio_buffer = []
        self._prefix_from_length_cut = False
        self.speech_count = 0
        self.no_speech_count = 0
        self.continuous_no_speech_count = 0
        self.counter = 0
        self.last_slice_second = 0.0
        self._timeline_offset = 0.0
        self.capture_started_at = None
        self.first_speech_at = None
        self.last_speech_at = None
        self.last_latency_trace = None
        self.slicing_mode = (slicing_mode or 'omnivad_native').strip().lower()
        if self.slicing_mode not in ('legacy', 'omnivad_native'):
            raise ValueError(f'Unsupported slicing mode: {slicing_mode}')
        normalized_vad_backend = (vad_backend or 'firered').strip().lower()
        if self.slicing_mode == 'omnivad_native' and (disable_vad or normalized_vad_backend != 'firered'):
            raise ValueError('OmniVAD native slicing requires enabled FireRed VAD.')
        self._adaptive_start = None
        self._adaptive_cut = False
        if self.slicing_mode == 'omnivad_native' and omnivad_adaptive_cut_enabled:
            if not max_audio_length < omnivad_adaptive_cut_max_audio_length <= 30:
                raise ValueError('強制切段上限須大於原生模式最大音訊長度，且不可超過 30 秒')
            if not 6 <= omnivad_adaptive_cut_depth_db <= 24:
                raise ValueError('音量降幅須介於 6 到 24 dB 之間')
            self._adaptive_start = max_audio_length
            self.max_audio_length = omnivad_adaptive_cut_max_audio_length
            self._adaptive_depth_db = omnivad_adaptive_cut_depth_db
            # Five 10 ms frames cover the retained 48 ms, including the split frame.
            self._recent_native = collections.deque(maxlen=5)
        self._native_active = False
        self._native_end_pending = False
        self._native_end_sample = None
        self.native_short_segment_target = max(0.0, min(1.5, float(native_short_segment_target)))
        self.native_short_segment_wait = max(0.0, min(0.35, float(native_short_segment_wait)))
        self.last_slice_boundary = None
        self._native_total_samples = 0
        self._native_buffer_samples = 0
        self._native_prefix_frames = max(0, math.ceil(prefix_retention_length * SAMPLE_RATE /
                                                       FIRERED_FRAME_LENGTH))
        self._native_silence_reset_threshold = (
            max(0, round(float(native_silence_vad_reset_s) * SAMPLE_RATE))
            if native_silence_vad_reset_s and float(native_silence_vad_reset_s) > 0
            else 0
        )
        self._native_silence_samples = 0
        self._native_silence_reset_done = False
        self._native_vad_silence_resets = 0
        self._partial_slot = partial_slot
        self._early_partial_trigger_samples = (
            max(0, round(float(early_partial_trigger_s) * SAMPLE_RATE))
            if partial_slot is not None and early_partial_trigger_s and float(early_partial_trigger_s) > 0
            else 0
        )
        self._early_partial_interval_samples = (
            max(0, round(float(early_partial_interval_s) * SAMPLE_RATE))
            if early_partial_interval_s and float(early_partial_interval_s) > 0
            else 0
        )
        self._early_partial_max_updates = max(1, int(early_partial_max_updates))
        self._on_partial_cancel = on_partial_cancel
        self._active_segment_id = None
        self._early_partial_count = 0
        self._next_early_partial_samples = self._early_partial_trigger_samples
        self._active_speech_samples = 0

        self.disable_vad = disable_vad
        if not self.disable_vad:
            native_options = None
            if self.slicing_mode == 'omnivad_native':
                native_options = {
                    'smooth_window_size': max(1, int(omnivad_smooth_window_size)),
                    'pad_start_frame': max(0, int(omnivad_pad_start_frame)),
                    'min_speech_frame': max(1, int(omnivad_min_speech_frame)),
                    'max_speech_frame': max(1, int(omnivad_max_speech_frame)),
                    'min_silence_frame': max(1, int(omnivad_min_silence_frame)),
                }
            effective_vad_threshold = omnivad_threshold if self.slicing_mode == 'omnivad_native' else vad_threshold
            self.vad = create_vad_adapter(vad_backend, effective_vad_threshold,
                                          firered_vad_model_path, native_options)
            self.initial_vad_threshold = effective_vad_threshold
            self.vad_threshold = effective_vad_threshold
            self.vad_neg_threshold = _get_neg_threshold(effective_vad_threshold)
            self.vad_every_n_frames = max(1, int(vad_every_n_frames))
            self._last_speech_prob = 0.0
            self.dynamic_vad_threshold = dynamic_vad_threshold
            if self.dynamic_vad_threshold:
                self.vad_lookback_length = round(30 / FRAME_DURATION)  # 30 seconds
                self.vad_prob_buffer = collections.deque(maxlen=self.vad_lookback_length)
                self.vad_recalc_interval = round(5 / FRAME_DURATION)  # 5 seconds
                self.vad_recalc_quantile = 0.5
                self.min_vad_threshold = 0.0001
                self.max_vad_threshold = 0.6

    def _record_speech_energy(self, frame):
        self._speech_sq_sum += np.square(frame, dtype=np.float64).sum()
        self._speech_sample_count += frame.size

    def put(self, audio: np.array, frame_received_at: float | None = None):
        if frame_received_at is None:
            frame_received_at = time.perf_counter()
        if self.capture_started_at is None:
            self.capture_started_at = frame_received_at
        self.counter += 1
        if self.disable_vad:
            # VAD 已停用（Qwen3 ASR 模式）：所有音訊幀視為有語音，直接累積
            self.audio_buffer.append(audio)
            self.speech_count += 1
            if self.first_speech_at is None:
                self.first_speech_at = frame_received_at
            self.last_speech_at = frame_received_at
            return

        if self.slicing_mode == 'omnivad_native':
            self._put_native(audio, frame_received_at)
            return

        # VAD 跳幀優化：第一幀仍執行推論，後續連續語音 / 連續靜音都可沿用上一幀結果，
        # 避免在長時間靜音時仍每 32ms 執行一次 VAD 造成不必要的 CPU 佔用。
        # 這會讓語音 / 靜音狀態切換的偵測最多延後 N * FRAME_DURATION，
        # 但在 vad_every_n_frames=3 時額外延遲僅約 64ms，實務上可接受。
        in_continuous_segment = self.speech_count > 0 or self.no_speech_count > 0
        if self.vad_every_n_frames > 1 and in_continuous_segment and self.counter % self.vad_every_n_frames != 0:
            speech_prob = self._last_speech_prob
        else:
            speech_prob = self.vad.get_speech_prob(audio)
            self._last_speech_prob = speech_prob
        is_speech = speech_prob > (self.vad_neg_threshold if self.speech_count else self.vad_threshold)
        if is_speech:
            self._record_speech_energy(audio)
            self.audio_buffer.append(audio)
            self.speech_count += 1
            self.continuous_no_speech_count = 0
            if self.first_speech_at is None:
                self.first_speech_at = frame_received_at
            self.last_speech_at = frame_received_at
        else:
            if self.speech_count == 0 and self.no_speech_count == 1:
                # Keep the idle buffer bounded. This branch contains no speech,
                # so advancing the source timestamp without emitting an ASR task
                # is intentional.
                self.slice()
            self.audio_buffer.append(audio)
            self.no_speech_count += 1
            self.continuous_no_speech_count += 1

        if self.dynamic_vad_threshold:
            self.vad_prob_buffer.append(speech_prob)
            if len(self.vad_prob_buffer) >= self.vad_lookback_length and self.counter % self.vad_recalc_interval == 0:
                data = np.array(self.vad_prob_buffer)
                new_vad_threshold = np.quantile(data, self.vad_recalc_quantile, method='linear')
                self.vad_threshold = self.vad_threshold * 0.25 + new_vad_threshold * 0.75
                self.vad_threshold = max(self.vad_threshold, self.min_vad_threshold)
                self.vad_threshold = min(self.vad_threshold, self.max_vad_threshold)
                self.vad_neg_threshold = _get_neg_threshold(self.vad_threshold)

    def _put_native(self, audio: np.array, frame_received_at: float):
        for chunk, event in self.vad.process_native_events(audio):
            self.audio_buffer.append(chunk)
            self._native_total_samples += len(chunk)
            self._native_buffer_samples += len(chunk)
            if self._adaptive_start is not None:
                self._recent_native.append((event is not None and event.is_speech,
                                            frame_received_at, self.last_speech_at))
            if event is not None and event.is_speech_start:
                self._native_silence_samples = 0
                self._native_silence_reset_done = False
                self._native_active = True
                self._native_end_pending = False
                self._native_end_sample = None
                self.speech_count = max(1, self.speech_count)
                if self.first_speech_at is None:
                    self.first_speech_at = frame_received_at
                if self.capture_started_at is None:
                    self.capture_started_at = frame_received_at
            if event is not None and event.is_speech:
                self._native_silence_samples = 0
                self._native_silence_reset_done = False
                self._record_speech_energy(chunk)
                self.speech_count = max(1, self.speech_count)
                self.last_speech_at = frame_received_at
                if self._early_partial_trigger_samples > 0:
                    self._active_speech_samples += len(chunk)
                    if (self._native_active
                            and self._next_early_partial_samples > 0
                            and self._active_speech_samples >= self._next_early_partial_samples):
                        self._emit_early_partial()
            if event is not None and event.is_speech_end:
                self._native_active = False
                self._native_end_pending = True
                self._native_end_sample = self._native_total_samples

            if self.speech_count == 0:
                while len(self.audio_buffer) > self._native_prefix_frames:
                    self._native_buffer_samples -= len(self.audio_buffer.pop(0))
                self.last_slice_second = (self._timeline_offset
                                          + (self._native_total_samples - self._native_buffer_samples) / SAMPLE_RATE)
                self.capture_started_at = frame_received_at
                if not self._native_active and self._native_silence_reset_threshold > 0:
                    self._native_silence_samples += len(chunk)
                    if (
                        not self._native_silence_reset_done
                        and self._native_silence_samples >= self._native_silence_reset_threshold
                    ):
                        reset_fn = getattr(self.vad, 'reset_states', None)
                        if callable(reset_fn):
                            reset_fn()
                        self._native_silence_reset_done = True
                        self._native_vad_silence_resets += 1

    def enable_early_partial(self, slot: LatestPartialSlot, trigger_s: float) -> None:
        """Attach the preview slot after construction, armed for the very first utterance."""
        self._partial_slot = slot
        self._early_partial_trigger_samples = max(1, round(trigger_s * SAMPLE_RATE))
        self._next_early_partial_samples = self._early_partial_trigger_samples

    def _emit_early_partial(self) -> None:
        if self._partial_slot is None:
            return
        slot_mode = getattr(self._partial_slot, 'mode', LatestPartialSlot.MODE_PERIODIC)
        if slot_mode == LatestPartialSlot.MODE_PAUSED:
            self._next_early_partial_samples = 0
            return
        if self._early_partial_count > 0:
            if (slot_mode != LatestPartialSlot.MODE_PERIODIC
                    or self._early_partial_interval_samples <= 0
                    or self._early_partial_count >= self._early_partial_max_updates):
                self._next_early_partial_samples = 0
                return
            # Skip a late refresh if hard-cut Final is imminent (< 0.5s away).
            if (self.max_audio_length - self._buffer_duration()) < 0.5:
                self._next_early_partial_samples = 0
                return
        frames = self.prefix_audio_buffer + self.audio_buffer
        if not frames:
            return
        snapshot = np.concatenate(frames).copy()
        if self._active_segment_id is None:
            self._active_segment_id = TranslationTask.reserve_segment_id()
        self._early_partial_count += 1
        if (self._early_partial_interval_samples > 0
                and self._early_partial_count < self._early_partial_max_updates):
            self._next_early_partial_samples = (
                self._active_speech_samples + self._early_partial_interval_samples
            )
        else:
            self._next_early_partial_samples = 0
        self._partial_slot.offer(PartialASRJob(
            segment_id=self._active_segment_id,
            generation=self._partial_slot.generation,
            audio=snapshot,
            speech_samples=self._active_speech_samples,
            submitted_at=time.perf_counter(),
        ))

    def _reset_partial_segment(self, *, cancel: bool = False) -> int | None:
        segment_id = self._active_segment_id
        self._active_segment_id = None
        self._early_partial_count = 0
        self._next_early_partial_samples = self._early_partial_trigger_samples
        self._active_speech_samples = 0
        if segment_id is not None:
            if self._partial_slot is not None:
                self._partial_slot.invalidate(segment_id)
            if cancel and self._on_partial_cancel is not None:
                try:
                    self._on_partial_cancel(segment_id)
                except Exception:
                    pass
        return segment_id

    def _at_length_limit(self, duration):
        if self._adaptive_start is not None:
            return duration >= self.max_audio_length
        return duration > self.max_audio_length

    def _quiet_window(self):
        # Native frames are 10 ms. Only copy the trailing 1.5 seconds.
        context = np.concatenate(self.audio_buffer[-150:])[-int(1.5 * SAMPLE_RATE):]
        window = int(0.096 * SAMPLE_RATE)
        if len(context) < window:
            return False
        power = np.square(context, dtype=np.float64)
        quiet = np.sqrt(power[-window:].mean()) + 1e-9
        reference = np.sqrt(power.mean()) + 1e-9
        return 20 * np.log10(quiet / reference) <= -self._adaptive_depth_db

    def should_slice(self):
        audio_length = self._buffer_duration()
        if audio_length < self.min_audio_length:
            return False
        if self._at_length_limit(audio_length):
            return True
        if self.slicing_mode == 'omnivad_native':
            if self._adaptive_start is not None and self._native_active and audio_length >= self._adaptive_start:
                self._adaptive_cut = self._quiet_window()
                return self._adaptive_cut
            if not (self.speech_count > 0 and self._native_end_pending):
                return False
            if self._native_end_sample is not None and self.native_short_segment_target:
                tail = (self._native_total_samples-self._native_end_sample)/SAMPLE_RATE
                speech_duration = audio_length-tail
                if speech_duration < self.native_short_segment_target and tail < self.native_short_segment_wait:
                    return False
            return True
        if self.dynamic_no_speech_threshold:
            no_speech_threshold = _get_dynamic_no_speech_threshold(audio_length, self.initial_no_speech_threshold,
                                                                   self.target_audio_length)
        else:
            no_speech_threshold = self.static_no_speech_threshold
        if self.continuous_no_speech_count * FRAME_DURATION >= no_speech_threshold:
            return True
        return False

    def _buffer_duration(self):
        if self.slicing_mode == 'omnivad_native':
            if self._native_buffer_samples is None:  # Partial instance with an external buffer.
                return sum(map(len, self.audio_buffer)) / SAMPLE_RATE
            return self._native_buffer_samples / SAMPLE_RATE
        return len(self.audio_buffer) * FRAME_DURATION

    def slice(self):
        slice_emitted_at = time.perf_counter()
        self.last_audio_overlap_ms = (
            sum(map(len, self.prefix_audio_buffer)) * 1000 / SAMPLE_RATE
            if self._prefix_from_length_cut else 0
        )
        at_length_limit = self._at_length_limit(self._buffer_duration())
        self.last_slice_boundary = (
            'max_length' if self.slicing_mode == 'omnivad_native'
            and self._native_active and at_length_limit else 'speech_end'
        )
        concatenate_buffer = self.prefix_audio_buffer + self.audio_buffer
        concatenate_audio = np.concatenate(concatenate_buffer)
        self._native_buffer_samples = 0
        self.audio_buffer = []
        tail_count = 0
        tail_energy = 0.0
        tail_samples = 0
        tail_last_speech = None
        if self._adaptive_cut:
            self._adaptive_cut = False
            self.last_slice_boundary = 'adaptive_pause'
            tail_count = ADAPTIVE_TAIL_SAMPLES
            self.audio_buffer = [concatenate_audio[-tail_count:].copy()]
            self._native_buffer_samples = tail_count
            concatenate_audio = concatenate_audio[:-tail_count]
            # Only VAD-positive samples contributed to speech RMS.
            remaining = tail_count
            for frame, (speech, received, previous) in zip(reversed(concatenate_buffer),
                                                           reversed(self._recent_native)):
                size = min(remaining, len(frame))
                if speech:
                    tail_energy += np.square(frame[-size:], dtype=np.float64).sum()
                    tail_samples += size
                    if tail_last_speech is None:
                        tail_last_speech = received
                remaining -= size
                if not remaining:
                    # The frame containing the cut contributes to both traces.
                    self.last_speech_at = received if speech and size < len(frame) else previous
                    break
            self._speech_sq_sum = max(0.0, self._speech_sq_sum - tail_energy)
            self._speech_sample_count -= tail_samples
        self.last_speech_rms = (float(np.sqrt(self._speech_sq_sum / self._speech_sample_count))
                                if self._speech_sample_count else None)
        self._speech_sq_sum = tail_energy
        self._speech_sample_count = tail_samples
        self._prefix_from_length_cut = (
            self.last_slice_boundary == 'max_length'
            if self.slicing_mode == 'omnivad_native' else at_length_limit
        )
        retention_count = self.prefix_retention_count
        if self.slicing_mode == 'omnivad_native':
            # Standby frames supply pre-roll for a new utterance. Only a hard cut needs overlap.
            retention_count = self._native_prefix_frames if self.last_slice_boundary == 'max_length' else 0
        if retention_count > 0:
            self.prefix_audio_buffer = concatenate_buffer[-retention_count:]
        else:
            self.prefix_audio_buffer = []
        self.speech_count = 0
        self.no_speech_count = 0
        self.continuous_no_speech_count = 0
        trace = LatencyTrace(
            audio_duration_ms=len(concatenate_audio) / SAMPLE_RATE * 1000,
            capture_started_at=self.capture_started_at,
            first_speech_at=self.first_speech_at,
            last_speech_at=self.last_speech_at,
            slice_emitted_at=slice_emitted_at,
            asr_queued_at=slice_emitted_at,
        )
        self.capture_started_at = slice_emitted_at if self.prefix_audio_buffer else None
        self.first_speech_at = None
        self.last_speech_at = None
        self.last_latency_trace = trace
        slice_second = (self._native_total_samples / SAMPLE_RATE
                        if self.slicing_mode == 'omnivad_native' else self.counter * FRAME_DURATION)
        slice_second += self._timeline_offset
        if tail_count:
            slice_second -= tail_count / SAMPLE_RATE
            self.capture_started_at = self._recent_native[0][1]
            self.last_speech_at = tail_last_speech
        last_slice_second = self.last_slice_second
        self.last_slice_second = slice_second
        self._native_end_pending = False
        self._native_end_sample = None
        if self.slicing_mode == 'omnivad_native' and self._native_active:
            # A length limit or adaptive pause may split active native speech. Keep
            # accepting the continuation because no second START event will occur.
            self.speech_count = 1
            self.first_speech_at = self.capture_started_at if tail_count else slice_emitted_at
        return concatenate_audio, (last_slice_second, slice_second)

    def loop(self, input_queue: queue.SimpleQueue[np.array], output_queue: queue.SimpleQueue[TranslationTask]):
        vad_reset_interval = round(60 * 5 / FRAME_DURATION)  # 5 minutes

        reset_context_pending = False
        activity = output_queue if isinstance(output_queue, ObservableTaskQueue) else None

        def emit_slice() -> None:
            nonlocal reset_context_pending
            reserved_id = self._reset_partial_segment(cancel=False)
            sliced_audio, time_range = self.slice()
            task = TranslationTask(sliced_audio, time_range, latency_trace=self.last_latency_trace,
                                   speech_rms=self.last_speech_rms, segment_id=reserved_id)
            task.audio_boundary = self.last_slice_boundary
            task.audio_overlap_ms = self.last_audio_overlap_ms
            task.reset_context = reset_context_pending
            output_queue.put(task)
            if activity is not None:
                activity.set_speech_pending(bool(self.speech_count))
            reset_context_pending = False

        def flush_buffer(*, eof: bool) -> None:
            if self.slicing_mode == 'omnivad_native':
                pending = self.vad.take_pending_audio()
                # Check the seeded tail before appending the partial VAD frame.
                if (eof and self.last_slice_boundary == 'adaptive_pause'
                        and len(self.audio_buffer) == 1
                        and len(self.audio_buffer[0]) + len(pending) < ADAPTIVE_TAIL_SAMPLES + FIRERED_FRAME_LENGTH):
                    self.audio_buffer.clear()
                    self._native_buffer_samples = 0
                    return
                if len(pending):
                    self.audio_buffer.append(pending)
                    self._native_total_samples += len(pending)
                    self._native_buffer_samples += len(pending)
            if (self.speech_count > 0 and any(len(frame) for frame in self.audio_buffer)
                    and (eof or self._buffer_duration() >= self.min_audio_length)):
                emit_slice()
            elif self.audio_buffer:
                # Do not merge a short/noise-only tail across a transport gap.
                self._reset_partial_segment(cancel=True)
                self.slice()
            elif self._active_segment_id is not None:
                self._reset_partial_segment(cancel=True)

        while True:
            if isinstance(input_queue, AudioSourceQueue):
                audio, advance, arrived_at = input_queue.get_with_arrival()
                self._timeline_offset += advance
                self.last_slice_second += advance
            else:
                audio = input_queue.get()
                arrived_at = None
            if audio is None:
                flush_buffer(eof=True)
                if self._partial_slot is not None:
                    self._partial_slot.clear()
                output_queue.put(None)
                break
            if audio is AUDIO_STREAM_GAP:
                flush_buffer(eof=False)
                self._reset_partial_segment(cancel=True)
                if self._partial_slot is not None:
                    self._partial_slot.clear()
                self.prefix_audio_buffer.clear()
                self._prefix_from_length_cut = False
                self.capture_started_at = None
                self.first_speech_at = None
                self.last_speech_at = None
                reset_context_pending = True
                if self.preprocessor is not None:
                    self.preprocessor.reset()
                if not self.disable_vad:
                    self.vad.reset_states()
                    if self.dynamic_vad_threshold:
                        self.vad_prob_buffer.clear()
                        self.vad_threshold = self.initial_vad_threshold
                        self.vad_neg_threshold = _get_neg_threshold(self.vad_threshold)
                    self._last_speech_prob = 0.0
                    self._native_active = False
                    self._native_end_pending = False
                    self._native_silence_samples = 0
                    self._native_silence_reset_done = False
                    self.speech_count = 0
                if activity is not None:
                    activity.set_speech_pending(False)
                continue
            if self.preprocessor is not None:
                audio = self.preprocessor.process(audio)
            self.put(audio, arrived_at)
            if activity is not None:
                activity.set_speech_pending(bool(self.speech_count))
            if self.should_slice():
                emit_slice()
            if (not self.disable_vad and self.slicing_mode == 'legacy'
                    and self.counter % vad_reset_interval == 0):
                self.vad.reset_states()
