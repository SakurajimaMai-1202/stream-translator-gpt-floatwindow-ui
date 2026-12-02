import pytest

from backend.core import translator


@pytest.mark.parametrize("flag", ["whisper_filters", "transcription_filters"])
@pytest.mark.parametrize(
    ("filters", "expected"),
    [
        ([], "none"),
        (["emoji_filter", "repetition_filter"], "emoji_filter,repetition_filter"),
        (None, None),
    ],
)
def test_cli_serializes_whisper_filters(monkeypatch, flag, filters, expected):
    monkeypatch.setattr(translator, "_resolve_profile_python", lambda *args: None)
    monkeypatch.setattr(translator, "_get_supported_cli_args", lambda *args: frozenset({flag}))
    context = translator.TranslationContext({"whisper_filters": filters}, "whisper-filters")
    command = context._build_command_args()

    arg_name = f"--{flag}"
    if expected is None:
        assert arg_name not in command
    else:
        assert command[command.index(arg_name) + 1] == expected
