import gc
import threading
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any

from .common import INFO
from .audio_transcriber import (OpenaiWhisper, FasterWhisper, SimulStreaming, RemoteOpenaiTranscriber, HFTranscriber,
                                Qwen3ASRTranscriber, NemoASRTranscriber, SenseVoiceTranscriber,
                                FunASRNanoTranscriber)
from .runtime_accelerator import resolve_qwen3_device_map
from .sherpa_onnx_transcriber import SherpaOnnxTranscriber


@dataclass(frozen=True)
class ASRConfig:
    backend: str
    model: str | None
    language: str | None
    processing_proxy: str | None
    transcription_filters: str
    print_result: bool
    output_timestamps: bool
    disable_transcription_context: bool
    transcription_initial_prompt: str | None
    asr_corrections_enabled: bool = False
    asr_correction_log_enabled: bool = False
    asr_correction_learning_enabled: bool = False
    asr_correction_rules: str | None = None
    asr_corrections_case_sensitive: bool = False
    use_faster_whisper: bool = False
    openai_transcription_model: str | None = None
    qwen3_asr_model: str | None = None
    qwen3_asr_dtype: str | None = None
    qwen3_asr_device_map: str | None = None
    qwen3_asr_max_new_tokens: int | None = None
    qwen3_asr_quantization: str | None = None
    qwen3_asr_bnb_4bit_quant_type: str | None = None
    qwen3_asr_bnb_4bit_use_double_quant: bool = False
    runtime_profile: str | None = "cuda"
    asr_compute_backend: str | None = "auto"
    runtime_device_policy: str | None = "auto_discrete"
    runtime_allow_integrated_gpu: bool = False
    nemo_asr_model: str | None = None
    nemo_asr_device: str | None = None
    nemo_asr_decoding: str | None = None
    nemo_asr_dtype: str | None = None
    sensevoice_model: str | None = None
    sensevoice_device: str | None = None
    fun_asr_model: str | None = None
    fun_asr_device: str | None = None
    qwen3_rms_threshold: float | None = None

    def fingerprint(self) -> tuple[tuple[str, str], ...]:
        return tuple(sorted((key, str(value)) for key, value in self.__dict__.items()))

    def label(self) -> str:
        model = self.qwen3_asr_model or self.nemo_asr_model or self.openai_transcription_model or self.model or ""
        if (self.asr_compute_backend or "auto").lower() == "cpu" and self.backend in {
            "qwen3", "nemo", "sensevoice", "fun_asr"
        }:
            model = (
                self.qwen3_asr_model or self.nemo_asr_model or self.sensevoice_model
                or self.fun_asr_model or self.model or ""
            )
            quantization = "quantized" if model == "oboroge0/Haas-ja-v1.0-onnx-quantized" else "int8"
            return f"sherpa-onnx: {model} (cpu, {quantization})"
        extra = []
        if self.backend == "qwen3":
            extra.append(str(self.qwen3_asr_device_map or "auto"))
            extra.append(str(self.qwen3_asr_quantization or "none"))
        elif self.backend == "nemo":
            extra.append(str(self.nemo_asr_device or "auto"))
            extra.append(str(self.nemo_asr_decoding or "tdt"))
            extra.append(str(self.nemo_asr_dtype or "bfloat16"))
        elif self.backend == "sensevoice":
            extra.append(str(self.sensevoice_device or "auto"))
        elif self.backend == "fun_asr":
            extra.append(str(self.fun_asr_device or "auto"))
        suffix = f" ({', '.join(extra)})" if extra else ""
        return f"{self.backend}: {model}{suffix}"


def normalize_language(language: str | None) -> str | None:
    if language is None:
        return None
    language = str(language).strip()
    return None if not language or language == "auto" else language


def build_asr_config(options: dict[str, Any]) -> ASRConfig:
    backend = "whisper"
    if options.get("use_openai_transcription_api"):
        backend = "openai_api"
    elif options.get("use_hf_asr"):
        backend = "hf"
    elif options.get("use_qwen3_asr"):
        backend = "qwen3"
    elif options.get("use_sensevoice_asr"):
        backend = "sensevoice"
    elif options.get("use_fun_asr"):
        backend = "fun_asr"
    elif options.get("use_nemo_asr"):
        backend = "nemo"
    elif options.get("use_simul_streaming") and options.get("use_faster_whisper"):
        backend = "faster_simul"
    elif options.get("use_simul_streaming"):
        backend = "simul"
    elif options.get("use_faster_whisper"):
        backend = "faster"

    model = options.get("model")
    if backend in {"openai_api", "qwen3", "nemo", "sensevoice", "fun_asr"}:
        model = None
    openai_transcription_model = (options.get("openai_transcription_model") or options.get("model")) if backend == "openai_api" else None
    qwen3_asr_model = (options.get("qwen3_asr_model") or options.get("model")) if backend == "qwen3" else None
    qwen3_asr_dtype = (
        options.get("qwen3_asr_dtype") or options.get("qwen3_dtype")
    ) if backend == "qwen3" else None
    qwen3_asr_device_map = options.get("qwen3_asr_device_map") if backend == "qwen3" else None
    qwen3_asr_max_new_tokens = options.get("qwen3_asr_max_new_tokens") if backend == "qwen3" else None
    qwen3_asr_quantization = options.get("qwen3_asr_quantization") if backend == "qwen3" else None
    qwen3_rms_threshold = None
    if backend == "qwen3":
        if not qwen3_asr_quantization and options.get("qwen3_load_in_4bit"):
            qwen3_asr_quantization = "4bit"
        qwen3_rms_threshold = options.get("qwen3_rms_threshold")
        if qwen3_rms_threshold is None:
            qwen3_rms_threshold = 0.005
    qwen3_asr_bnb_4bit_quant_type = options.get("qwen3_asr_bnb_4bit_quant_type") if backend == "qwen3" else None
    qwen3_asr_bnb_4bit_use_double_quant = (
        bool(options.get("qwen3_asr_bnb_4bit_use_double_quant")) if backend == "qwen3" else False)
    nemo_asr_model = (options.get("nemo_asr_model") or options.get("model")) if backend == "nemo" else None
    nemo_asr_device = options.get("nemo_asr_device") if backend == "nemo" else None
    nemo_asr_decoding = options.get("nemo_asr_decoding") if backend == "nemo" else None
    nemo_asr_dtype = options.get("nemo_asr_dtype") if backend == "nemo" else None
    sensevoice_model = (options.get("sensevoice_model") or options.get("model")) if backend == "sensevoice" else None
    sensevoice_device = options.get("sensevoice_device") if backend == "sensevoice" else None
    fun_asr_model = (options.get("fun_asr_model") or options.get("model")) if backend == "fun_asr" else None
    fun_asr_device = options.get("fun_asr_device") if backend == "fun_asr" else None

    return ASRConfig(
        backend=backend,
        model=model,
        language=normalize_language(options.get("language")),
        processing_proxy=options.get("processing_proxy"),
        transcription_filters=(options["transcription_filters"] if options.get("transcription_filters") is not None
                               else "emoji_filter,repetition_filter"),
        print_result=not bool(options.get("hide_transcribe_result")),
        output_timestamps=bool(options.get("output_timestamps")),
        disable_transcription_context=bool(options.get("disable_transcription_context")),
        transcription_initial_prompt=options.get("transcription_initial_prompt"),
        asr_corrections_enabled=bool(options.get("asr_corrections_enabled")),
        asr_correction_log_enabled=bool(options.get("asr_correction_log_enabled")),
        asr_correction_learning_enabled=bool(options.get("asr_correction_learning_enabled")),
        asr_correction_rules=options.get("asr_correction_rules"),
        asr_corrections_case_sensitive=bool(options.get("asr_corrections_case_sensitive")),
        use_faster_whisper=backend in {"faster", "faster_simul"},
        openai_transcription_model=openai_transcription_model,
        qwen3_asr_model=qwen3_asr_model,
        qwen3_asr_dtype=qwen3_asr_dtype,
        qwen3_asr_device_map=qwen3_asr_device_map,
        qwen3_asr_max_new_tokens=qwen3_asr_max_new_tokens,
        qwen3_asr_quantization=qwen3_asr_quantization,
        qwen3_rms_threshold=qwen3_rms_threshold,
        qwen3_asr_bnb_4bit_quant_type=qwen3_asr_bnb_4bit_quant_type,
        qwen3_asr_bnb_4bit_use_double_quant=qwen3_asr_bnb_4bit_use_double_quant,
        runtime_profile=options.get("runtime_profile", "cuda"),
        asr_compute_backend=options.get("asr_compute_backend", "auto"),
        runtime_device_policy=options.get("runtime_device_policy", "auto_discrete"),
        runtime_allow_integrated_gpu=bool(options.get("runtime_allow_integrated_gpu", False)),
        nemo_asr_model=nemo_asr_model,
        nemo_asr_device=nemo_asr_device,
        nemo_asr_decoding=nemo_asr_decoding,
        nemo_asr_dtype=nemo_asr_dtype,
        sensevoice_model=sensevoice_model,
        sensevoice_device=sensevoice_device,
        fun_asr_model=fun_asr_model,
        fun_asr_device=fun_asr_device,
    )


def create_transcriber(config: ASRConfig):
    asr_model = (
        config.qwen3_asr_model
        or config.nemo_asr_model
        or config.sensevoice_model
        or config.fun_asr_model
        or config.openai_transcription_model
        or config.model
    )
    common_args = {
        "transcription_filters": config.transcription_filters,
        "print_result": config.print_result,
        "output_timestamps": config.output_timestamps,
        "disable_transcription_context": config.disable_transcription_context,
        "transcription_initial_prompt": config.transcription_initial_prompt,
        "asr_corrections_enabled": config.asr_corrections_enabled,
        "asr_correction_log_enabled": config.asr_correction_log_enabled,
        "asr_correction_learning_enabled": config.asr_correction_learning_enabled,
        "asr_correction_rules": config.asr_correction_rules,
        "asr_corrections_case_sensitive": config.asr_corrections_case_sensitive,
        "asr_engine": config.backend,
        "asr_model": asr_model,
        "asr_output_language": config.language,
    }

    if (config.asr_compute_backend or "auto").lower() == "cpu" and config.backend in {
        "qwen3", "nemo", "sensevoice", "fun_asr"
    }:
        model = (
            config.qwen3_asr_model if config.backend == "qwen3" else
            config.nemo_asr_model if config.backend == "nemo" else
            config.sensevoice_model if config.backend == "sensevoice" else
            config.fun_asr_model
        )
        return SherpaOnnxTranscriber(model=model or "", language=config.language, **common_args)

    if config.backend == "faster_simul":
        return SimulStreaming(model=config.model,
                              language=config.language,
                              use_faster_whisper=True,
                              proxy=config.processing_proxy,
                              **common_args)
    if config.backend == "simul":
        return SimulStreaming(model=config.model,
                              language=config.language,
                              use_faster_whisper=False,
                              proxy=config.processing_proxy,
                              **common_args)
    if config.backend == "faster":
        return FasterWhisper(model=config.model, language=config.language, proxy=config.processing_proxy, **common_args)
    if config.backend == "openai_api":
        return RemoteOpenaiTranscriber(model=config.openai_transcription_model,
                                       language=config.language,
                                       proxy=config.processing_proxy,
                                       **common_args)
    if config.backend == "hf":
        return HFTranscriber(model=config.model, language=config.language, proxy=config.processing_proxy, **common_args)
    if config.backend == "qwen3":
        import torch

        qwen3_device_map, qwen3_dtype = resolve_qwen3_preload_runtime_options(torch, config)
        return Qwen3ASRTranscriber(model=config.qwen3_asr_model,
                                   language=config.language,
                                   proxy=config.processing_proxy,
                                   dtype=qwen3_dtype,
                                   device_map=qwen3_device_map,
                                   max_new_tokens=config.qwen3_asr_max_new_tokens,
                                   rms_threshold=0.005 if config.qwen3_rms_threshold is None else config.qwen3_rms_threshold,
                                   quantization=config.qwen3_asr_quantization,
                                   bnb_4bit_quant_type=config.qwen3_asr_bnb_4bit_quant_type,
                                   bnb_4bit_use_double_quant=config.qwen3_asr_bnb_4bit_use_double_quant,
                                   **common_args)
    if config.backend == "nemo":
        import torch

        device = resolve_qwen3_device_map(
            torch_module=torch,
            requested_device_map=config.nemo_asr_device,
            runtime_profile=config.runtime_profile,
            device_policy=config.runtime_device_policy,
            allow_integrated_gpu=config.runtime_allow_integrated_gpu,
        )
        return NemoASRTranscriber(model=config.nemo_asr_model,
                                  proxy=config.processing_proxy,
                                  language=config.language,
                                  device=device,
                                  decoding=config.nemo_asr_decoding or "tdt",
                                  dtype=config.nemo_asr_dtype or "bfloat16",
                                  runtime_profile=config.runtime_profile or "cuda",
                                  **common_args)
    if config.backend == "sensevoice":
        import torch

        device = resolve_sensevoice_preload_device(torch, config)
        return SenseVoiceTranscriber(model=config.sensevoice_model,
                                     language=config.language,
                                     proxy=config.processing_proxy,
                                     device=device,
                                     **common_args)
    if config.backend == "fun_asr":
        import torch

        device = resolve_fun_asr_preload_device(torch, config)
        return FunASRNanoTranscriber(model=config.fun_asr_model,
                                     language=config.language,
                                     proxy=config.processing_proxy,
                                     device=device,
                                     **common_args)
    return OpenaiWhisper(model=config.model, language=config.language, **common_args)


def resolve_preload_config(config: ASRConfig) -> ASRConfig:
    if (config.asr_compute_backend or "auto").lower() == "cpu" and config.backend in {
        "qwen3", "nemo", "sensevoice", "fun_asr"
    }:
        return config
    if config.backend == "sensevoice":
        import torch
        return replace(config, sensevoice_device=resolve_sensevoice_preload_device(torch, config))
    if config.backend == "fun_asr":
        import torch
        return replace(config, fun_asr_device=resolve_fun_asr_preload_device(torch, config))
    if config.backend == "nemo":
        import torch
        return replace(config, nemo_asr_device=resolve_nemo_preload_device(torch, config),
                       nemo_asr_decoding=config.nemo_asr_decoding or "tdt",
                       nemo_asr_dtype=config.nemo_asr_dtype or "bfloat16")
    if config.backend != "qwen3":
        return config

    import torch
    device_map, dtype = resolve_qwen3_preload_runtime_options(torch, config)
    return replace(config, qwen3_asr_device_map=device_map, qwen3_asr_dtype=dtype)


def resolve_sensevoice_preload_device(torch_module: Any, config: ASRConfig) -> str:
    device = resolve_qwen3_device_map(
        torch_module=torch_module,
        requested_device_map=config.sensevoice_device,
        runtime_profile=config.runtime_profile,
        device_policy=config.runtime_device_policy,
        allow_integrated_gpu=config.runtime_allow_integrated_gpu,
    )
    print(f"{INFO}SenseVoice preload device resolved: {device} "
          f"(profile={config.runtime_profile}, policy={config.runtime_device_policy})")
    return device


def resolve_fun_asr_preload_device(torch_module: Any, config: ASRConfig) -> str:
    device = resolve_qwen3_device_map(
        torch_module=torch_module,
        requested_device_map=config.fun_asr_device,
        runtime_profile=config.runtime_profile,
        device_policy=config.runtime_device_policy,
        allow_integrated_gpu=config.runtime_allow_integrated_gpu,
    )
    print(f"{INFO}Fun-ASR Nano preload device resolved: {device} "
          f"(profile={config.runtime_profile}, policy={config.runtime_device_policy})")
    return device


def resolve_nemo_preload_device(torch_module: Any, config: ASRConfig) -> str:
    device = resolve_qwen3_device_map(
        torch_module=torch_module,
        requested_device_map=config.nemo_asr_device,
        runtime_profile=config.runtime_profile,
        device_policy=config.runtime_device_policy,
        allow_integrated_gpu=config.runtime_allow_integrated_gpu,
    )
    print(f"{INFO}NVIDIA Parakeet preload device resolved: {device} "
          f"(profile={config.runtime_profile}, policy={config.runtime_device_policy})")
    return device


def resolve_qwen3_preload_runtime_options(torch_module: Any, config: ASRConfig) -> tuple[str, str | None]:
    device_map = resolve_qwen3_device_map(
        torch_module=torch_module,
        requested_device_map=config.qwen3_asr_device_map,
        runtime_profile=config.runtime_profile,
        device_policy=config.runtime_device_policy,
        allow_integrated_gpu=config.runtime_allow_integrated_gpu,
    )
    dtype = config.qwen3_asr_dtype
    if device_map == "cpu" and str(dtype).lower() in {"bfloat16", "float16"}:
        dtype = "float32"
        print(f"{INFO}Qwen3-ASR preload fell back to CPU; using float32 dtype for compatibility")
    print(f"{INFO}Qwen3-ASR preload device map resolved: {device_map} "
          f"(profile={config.runtime_profile}, policy={config.runtime_device_policy})")
    return device_map, dtype


class PreloadedTranscriberManager:

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.transcriber = None
        self.config: ASRConfig | None = None
        self.loaded_at: datetime | None = None
        self.in_use = False
        self.status = "empty"
        self.error: str | None = None

    def preload(self, config: ASRConfig) -> str:
        if config.backend == "openai_api":
            raise ValueError("OpenAI Transcription API is remote and does not need ASR preloading.")

        config = resolve_preload_config(config)

        with self._lock:
            if self.in_use:
                raise RuntimeError("ASR model is currently in use. Stop the running task before preloading.")
            if self.transcriber is not None and self.matches(config):
                return f"ASR model already preloaded: {config.label()}"
            self._unload_locked()
            self.error = None
            self.status = "loading"

        print(f"{INFO}Preloading ASR model: {config.label()}")
        try:
            transcriber = create_transcriber(config)
        except Exception as e:
            with self._lock:
                self.error = str(e)
                self.status = "error"
            raise

        with self._lock:
            self.transcriber = transcriber
            self.config = config
            self.loaded_at = datetime.now(timezone.utc)
            self.status = "loaded"
        return f"ASR model preloaded: {config.label()}"

    def unload(self) -> str:
        with self._lock:
            if self.in_use:
                raise RuntimeError("ASR model is currently in use. Stop the running task before unloading.")
            if self.transcriber is None:
                self._unload_locked()
                return "No ASR model is preloaded."
            label = self.config.label() if self.config else "unknown"
            self._unload_locked()
        self._cleanup()
        return f"ASR model unloaded: {label}"

    def matches(self, config: ASRConfig) -> bool:
        with self._lock:
            return self.config is not None and self.config.fingerprint() == config.fingerprint()

    def get_for_run(self, config: ASRConfig):
        config = resolve_preload_config(config)
        with self._lock:
            if self.transcriber is None:
                return None
            if not self.matches(config):
                loaded = self.config.label() if self.config else "unknown"
                raise RuntimeError(
                    f"Preloaded ASR model does not match current settings. Loaded: {loaded}. Current: {config.label()}. "
                    "Preload again or unload the model before running.")
            if self.in_use:
                raise RuntimeError("Preloaded ASR model is already in use.")
            self.in_use = True
            self.status = "running"
            transcriber = self.transcriber
        if hasattr(transcriber, "prepare_for_reuse"):
            transcriber.prepare_for_reuse()
        return transcriber

    def release(self) -> None:
        with self._lock:
            self.in_use = False
            if self.transcriber is not None:
                self.status = "loaded"

    def status_text(self) -> str:
        with self._lock:
            if self.status == "error":
                return f"ASR preload error: {self.error or 'unknown error'}"
            if self.transcriber is None:
                return "No ASR model preloaded."
            state = "running" if self.in_use else self.status
            return f"ASR model {state}: {self.config.label() if self.config else 'unknown'}"

    def _unload_locked(self) -> None:
        self.transcriber = None
        self.config = None
        self.loaded_at = None
        self.status = "empty"
        self.error = None

    @staticmethod
    def _cleanup() -> None:
        gc.collect()
        try:
            import torch
            if getattr(torch, "cuda", None) and torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass
