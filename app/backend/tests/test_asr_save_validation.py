import asyncio
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from backend.api import config


@pytest.mark.parametrize("section,field,rows", [
    ("terminology", "glossary_list", {}),
    ("terminology", "glossary_list", [{"original": "猫", "aliases": [1]}]),
    ("terminology", "glossary_list", [{"original": " "}]),
    ("terminology", "glossary_list", [{"original": "猫", "translated": {}}]),
    ("transcription", "asr_correction_rules", "{"),
    ("transcription", "asr_correction_rules", [None]),
])
def test_invalid_save_never_writes(monkeypatch, section, field, rows):
    manager = Mock()
    manager.return_value.get_config.return_value = {}
    monkeypatch.setattr(config, "get_config_manager", manager)
    with pytest.raises(HTTPException) as error:
        asyncio.run(config.update_section(section, {field: rows}, Mock()))
    assert error.value.status_code == 422
    assert not error.value.detail.isascii()
    manager.return_value.update_config.assert_not_called()


def test_legacy_aliases_and_asr_only_glossary():
    data = {
        "terminology": {"glossary_list": [{"original": "猫", "translated": "", "aliases": "a,b"}]},
        "transcription": {"asr_correction_rules": '[{"canonical":"猫"}]'},
    }
    config._validate_asr_terms(data)
    assert data["transcription"]["asr_correction_rules"] == [{"canonical": "猫"}]


@pytest.mark.parametrize("version", [1, 2])
def test_load_save_legacy(tmp_path, monkeypatch, version):
    import yaml
    from unittest.mock import AsyncMock

    path = tmp_path / "config.yaml"
    rows = [None, {}, {"original": ""}]
    path.write_text(yaml.safe_dump({
        "terminology": {"schema_version": version, "glossary_list": rows,
                        "terminology_glossary": {"Legacy": "Target"}},
        "transcription": {"asr_correction_rules": [None, {}, {"canonical": "abc"}]},
    }), encoding="utf8")
    manager = config.ConfigManager(path)
    monkeypatch.setattr(config, "get_config_manager", lambda: manager)
    monkeypatch.setattr(config, "publish_app_event", AsyncMock())
    loaded = manager.get_config()
    asyncio.run(config.update_full_config(loaded, Mock()))
    saved = manager.get_config()["terminology"]["glossary_list"]
    assert saved == loaded["terminology"]["glossary_list"]
    for extra in (None, {"original": " "}):
        with pytest.raises(HTTPException) as error:
            asyncio.run(config.update_section("terminology", {"glossary_list": saved + [extra]}, Mock()))
        assert error.value.status_code == 422


@pytest.mark.parametrize("upload", [False, True])
def test_import_skips_invalid_rows(monkeypatch, upload):
    import yaml
    from unittest.mock import AsyncMock

    manager = Mock()
    manager.replace_config.side_effect = lambda data: data
    monkeypatch.setattr(config, "get_config_manager", lambda: manager)
    monkeypatch.setattr(config, "publish_app_event", AsyncMock())
    data = {"terminology": {"schema_version": 1, "glossary_list": [None, {"original": "ok"}]},
            "transcription": {"asr_correction_rules": [{}, None, {"canonical": "ok"}]}}
    if upload:
        result = asyncio.run(config.import_config_file(Mock(), Mock(read=AsyncMock(return_value=yaml.safe_dump(data)))))
    else:
        result = asyncio.run(config.import_config(data, Mock()))
    assert result["skipped_rows"] == 3
    saved = manager.replace_config.call_args.args[0]
    assert saved["terminology"]["glossary_list"] == [{"original": "ok"}]
    assert saved["transcription"]["asr_correction_rules"] == [{"canonical": "ok"}]


@pytest.mark.parametrize("broken", [None, "invalid", {}])
def test_save_migrated_broken_glossary(tmp_path, monkeypatch, broken):
    manager = config.ConfigManager(tmp_path / "config.yaml")
    legacy = manager._merge_with_defaults({})
    legacy["terminology"].pop("schema_version", None)
    legacy["terminology"].update(glossary_list=broken, terminology_glossary={"Legacy": "Target"})
    migrated, _ = manager._migrate_legacy_config(legacy)
    manager.replace_config(migrated)
    monkeypatch.setattr(config, "get_config_manager", lambda: manager)
    loaded = manager.get_config()
    config._write_config("update_config", loaded)
    assert manager.get_config()["terminology"]["glossary_list"] == [
        {"original": "Legacy", "translated": "Target", "aliases": [], "scope": "all"}
    ]
