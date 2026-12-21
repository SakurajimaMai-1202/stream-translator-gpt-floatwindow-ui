"""Tests for /api/terminology/term-candidates endpoints."""
from __future__ import annotations

import json
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.api import config as config_api_module
from backend.api import terminology as terminology_module
from backend.core.config_manager import ConfigManager


def test_term_candidates_list_filter_ignore_and_clear(tmp_path, monkeypatch):
    manager = ConfigManager(tmp_path / "config.yaml")
    monkeypatch.setattr(config_api_module, "get_config_manager", lambda: manager)
    monkeypatch.setattr(terminology_module, "_read_config", lambda: manager.get_config())

    cand_file = tmp_path / "glossary_term_candidates.json"
    cand_file.write_text(
        json.dumps(
            {
                "version": 1,
                "updated_at": "2026-12-21T00:00:00Z",
                "records": [
                    {
                        "term": "Blackwell",
                        "count": 4,
                        "examples": [{"source": "New Blackwell", "translated": "新 Blackwell"}],
                        "last_seen": "2026-12-21T00:00:01Z",
                    },
                    {
                        "term": "LLM",  # already in tech_keynote built-in preset -> filtered
                        "count": 5,
                        "examples": [],
                        "last_seen": "2026-12-21T00:00:02Z",
                    },
                    {
                        "term": "OnceOnly",  # count < 2 -> filtered
                        "count": 1,
                        "examples": [],
                        "last_seen": "2026-12-21T00:00:03Z",
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("STREAM_TRANSLATOR_TERM_CANDIDATE_PATH", str(cand_file))

    app = FastAPI()
    app.include_router(terminology_module.router, prefix="/api")
    client = TestClient(app)

    res = client.get("/api/terminology/term-candidates")
    assert res.status_code == 200
    assert [row["term"] for row in res.json()["candidates"]] == ["Blackwell"]

    res = client.post("/api/terminology/term-candidates/ignore", json={"term": "Blackwell"})
    assert res.status_code == 200
    assert res.json()["candidates"] == []
    assert "Blackwell" in manager.get_config()["terminology"]["ignored_term_candidates"]

    res = client.delete("/api/terminology/term-candidates")
    assert res.status_code == 200
    assert json.loads(cand_file.read_text(encoding="utf-8"))["records"] == []
