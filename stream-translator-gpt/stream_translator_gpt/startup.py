"""Engine diagnostics. Only report allow-listed settings, never the options dict."""
import logging
import os
import re
import sys


class EngineFormatter(logging.Formatter):
    def format(self, record):
        level = next(name for limit, name in (
            (40, "ERROR"), (30, "WARNING"), (20, "INFO"), (0, "DEBUG")
        ) if record.levelno >= limit)
        prefix = f"[{level}] "
        return prefix + super().format(record).replace("\n", "\n" + prefix)


def configure_logging(*, standalone=False):
    root = logging.getLogger()
    if root.handlers and (not standalone or any(h.get_name() == "engine-stderr" for h in root.handlers)):
        return
    level = os.environ.get("STREAM_TRANSLATOR_LOG_LEVEL", "INFO").strip().upper()
    if level not in {"DEBUG", "INFO", "WARNING", "ERROR"}:
        level = "INFO"
    handler = logging.StreamHandler(sys.stderr)
    handler.set_name("engine-stderr")
    handler.setFormatter(EngineFormatter())
    # SDK debug logs may contain request bodies, URLs and credentials.
    handler.setLevel(level)
    handler.addFilter(logging.Filter("stream_translator_gpt"))
    logging.basicConfig(handlers=[handler], force=standalone, level=level)


def _identifier(value):
    # Drop local directories, URL credentials and query strings.
    name = str(value or "-").split("?")[0].split("#")[0]
    if "://" in name or "@" in name or name.startswith(("sk-", "AIza")):
        return "***"
    if "\\" in name or name.startswith("/") or name.count("/") > 1:
        name = re.split(r"[/\\]", name)[-1]
    return name if re.fullmatch(r"[\w .:/+_-]{1,128}", name) else "***"


def _warn(message):
    print(f"[WARNING] {message}", file=sys.stderr, flush=True)


def slicing_summary(o, slicer):
    mode = getattr(slicer, "slicing_mode", o["slicing_mode"])
    legacy = ("target_audio_length", "continuous_no_speech_threshold",
              "disable_dynamic_no_speech_threshold", "vad_threshold",
              "disable_dynamic_vad_threshold", "vad_every_n_frames")
    active = dict(min_audio_length=o["min_audio_length"], max_audio_length=o["max_audio_length"],
                  prefix_retention_length=o["prefix_retention_length"])
    ignored = []
    if o.get("disable_vad"):
        active["vad"] = "off"
        ignored.extend((*legacy, "vad_backend"))
    else:
        active["vad_backend"] = o["vad_backend"]
    if mode == "omnivad_native":
        ignored.extend(legacy)
        active["adaptive_cut"] = bool(o.get("omnivad_adaptive_cut_enabled"))
        active["omnivad_threshold"] = o.get("omnivad_threshold", 0.35)
        for key, default in (("smooth_window_size", 5), ("pad_start_frame", 5),
                             ("min_speech_frame", 8), ("max_speech_frame", 2000),
                             ("min_silence_frame", 20)):
            active[key] = max(0 if key == "pad_start_frame" else 1, int(o.get("omnivad_" + key, default)))
        if getattr(slicer, "native_short_segment_target", 0):
            active.update(short_target=slicer.native_short_segment_target, short_wait=slicer.native_short_segment_wait)
        if o.get("omnivad_adaptive_cut_enabled"):
            active["adaptive_start"] = active["max_audio_length"]
            active.update(max_audio_length=slicer.max_audio_length, depth_db=o.get("omnivad_adaptive_cut_depth_db", 12))
        else:
            ignored.extend(("omnivad_adaptive_cut_max_audio_length", "omnivad_adaptive_cut_depth_db"))
        if (o.get("vad_every_n_frames", 1) not in (1, 2) or o.get("disable_dynamic_vad_threshold")
                or o.get("disable_dynamic_no_speech_threshold") or o["vad_threshold"] != 0.35
                or o["target_audio_length"] != 3 or o["continuous_no_speech_threshold"] != 0.5):
            _warn("原生切片模式會忽略舊版 VAD 設定。")
    else:
        ignored.extend("omnivad_" + key for key in (
            "threshold", "smooth_window_size", "pad_start_frame", "min_speech_frame", "max_speech_frame",
            "min_silence_frame", "adaptive_cut_enabled", "adaptive_cut_max_audio_length", "adaptive_cut_depth_db"))
        if o.get("omnivad_adaptive_cut_enabled"):
            _warn("自適應切片僅適用於原生模式。")
        if not o.get("disable_vad"):
            active.update(vad_threshold=o["vad_threshold"], vad_every_n_frames=max(1, int(o.get("vad_every_n_frames", 1))),
                          dynamic_vad=not o.get("disable_dynamic_vad_threshold"),
                          continuous_no_speech_threshold=o["continuous_no_speech_threshold"],
                          dynamic_silence=not o.get("disable_dynamic_no_speech_threshold"))
            if active["dynamic_silence"]:
                active["target_audio_length"] = o["target_audio_length"]
            else:
                ignored.append("target_audio_length")
    fields = " ".join(f"{key}={value}" for key, value in active.items())
    return f"slicing_mode={mode} {fields} ignored=" + (",".join(k for k in ignored if k in o) or "-")


def report_startup(o, asr, slicer, segmenter, translator, exporter, timings):
    model = getattr(asr, "model_id", None) or getattr(asr, "asr_model", None)
    if not model:
        candidate = getattr(asr, "model", None)
        model = candidate if isinstance(candidate, str) else o.get("model")
    device = getattr(asr, "device", None) or getattr(getattr(asr, "model", None), "device", None)
    if type(asr).__name__ == "SherpaOnnxTranscriber":
        device = "cpu"
    parts = [f"ASR backend={type(asr).__name__} model={_identifier(model)} "
             f"device={device or '-'} threads={getattr(asr, 'num_threads', '-')}",
             slicing_summary(o, slicer)]
    wait = getattr(segmenter, "assembler_wait_seconds", 0) * 1000
    bound = getattr(segmenter, "min_next_audio_ms", 0)
    enabled = getattr(segmenter, "assembler_enabled", False)
    skip = enabled and getattr(segmenter, "assembler_skip_idle_wait", False) and wait < bound
    parts.append(f"assembler={enabled} wait_ms={wait if enabled else 0:g} idle_skip={skip} bound_ms={bound:g}")
    if translator is None:
        parts.append("translation=off")
    else:
        client = translator.llm_client
        context = 0
        if client.family_optimizer_enabled:
            context = max(0, min(5, int(o.get(client.model_family + "_context_window", 3))))
        if client.history_size and translator.max_concurrency > 1:
            _warn("並行翻譯時，前一句可能尚未加入翻譯歷史。")
        if translator.timeout and translator.timeout <= translator.deadline_floor:
            _warn("翻譯逾時設定未超過最低剩餘時間，可能略過翻譯。")
        parts.append(f"provider={_identifier(client.provider)} model={_identifier(client.model)} "
                     f"max_concurrency={translator.max_concurrency} history_size={client.history_size} context={context} "
                     f"backlog_limit={translator.backlog_limit} max_age_s={translator.backlog_max_age} "
                     f"breaker={translator.breaker.threshold} cooldown_s={translator.breaker.cooldown} "
                     f"deadline_s={translator.timeout} floor_s={translator.deadline_floor} retry={translator.retry_if_translation_fails}")
    outputs = [name for name, key in (("timestamps", "output_timestamps"), ("latency", "show_latency_log"),
               ("json", "emit_json_events"), ("original", "output_whisper_result"), ("paired", "require_translation"))
               if getattr(exporter, key, False)]
    for name in ("file", "discord", "telegram", "cqhttp", "subtitle_share"):
        if getattr(exporter, name + "_queue", None) is not None:
            outputs.append(name)
    parts.append("output=" + (",".join(outputs) or "-"))
    parts.append("ms " + " ".join(f"{k}={v:.1f}" if v is not None else f"{k}=preloaded" for k, v in timings.items()))
    print("[INFO] 生效設定 " + " | ".join(parts), file=sys.stderr, flush=True)
