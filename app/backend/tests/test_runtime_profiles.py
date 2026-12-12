from backend.core.runtime_profiles import default_runtime_config, get_runtime_capabilities, normalize_runtime_profile


def test_gpu_profiles_default_qwen3_to_bfloat16():
    assert get_runtime_capabilities("cuda").qwen3_default_dtype == "bfloat16"
    assert get_runtime_capabilities("rocm").qwen3_default_dtype == "bfloat16"


def test_cpu_profile_defaults_qwen3_to_float32():
    capabilities = get_runtime_capabilities("cpu")

    assert capabilities.qwen3_default_dtype == "float32"
    assert capabilities.default_device_policy == "cpu"


def test_rocm_profile_engines():
    capabilities = get_runtime_capabilities("rocm")

    assert capabilities.status == "experimental"
    assert capabilities.local_asr_engines == ("qwen3-asr", "sensevoice")


def test_unknown_profile_falls_back_to_cuda():
    assert normalize_runtime_profile("something-new") == "cuda"
    assert default_runtime_config("something-new")["profile"] == "cuda"
