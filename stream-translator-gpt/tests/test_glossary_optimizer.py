"""Tests for GlossaryHitTracker, TermCandidateCollector, and hit-prioritized term selection."""
from __future__ import annotations

import json
from types import SimpleNamespace

from stream_translator_gpt.glossary_optimizer import (
    GlossaryHitTracker,
    TermCandidateCollector,
    extract_term_candidates,
)
from stream_translator_gpt.hy_mt3 import TermIndex, select_terms


def test_hit_tracker_prioritizes_frequent_terms_when_limit_is_tight():
    glossary = {
        "アルファ": "Alpha",
        "ベータ": "Beta",
        "ガンマ": "Gamma",
        "デルタ": "Delta",
    }
    index = TermIndex(glossary)
    tracker = GlossaryHitTracker()

    # Warm up Gamma and Delta as frequent terms in this session.
    for _ in range(5):
        tracker.record_hits({"ガンマ": "Gamma", "デルタ": "Delta"})
    tracker.record_hits({"ベータ": "Beta"})

    sentence = "アルファとベータとガンマとデルタが揃った"
    # Without hit scores, first 2 spans win.
    plain = index.match(sentence, limit=2)
    assert set(plain.keys()) == {"アルファ", "ベータ"}

    # With hit scores, high-frequency terms Gamma and Delta win the 2-term budget.
    ranked = index.match(sentence, limit=2, hit_scores=tracker.score)
    assert set(ranked.keys()) == {"ガンマ", "デルタ"}


def test_select_terms_prioritizes_hot_background_terms():
    glossary = {
        "すいちゃん": "星街",
        "みこち": "35",
        "ぺこら": "佩克拉",
        "フブキ": "吹雪",
    }
    index = TermIndex(glossary)
    tracker = GlossaryHitTracker()
    for _ in range(4):
        tracker.record_hits({"フブキ": "吹雪", "ぺこら": "佩克拉"})
    settings = SimpleNamespace(max_terms=5, context_window=3, max_context_chars=500)

    hits, background = select_terms(
        index,
        source="今日は雑談です",
        previous=["すいちゃんとみこちとぺこらとフブキが来た"],
        settings=settings,
        repair=False,
        protected=(),
        hit_scores=tracker.score,
    )
    assert hits == {}
    assert set(background.keys()) == {"ぺこら", "フブキ"}


def test_extract_term_candidates_and_collector_persist(tmp_path):
    candidates = extract_term_candidates(
        "Today we launch Blackwell and TensorRT with コメント and ブラックウェル"
    )
    assert "Blackwell" in candidates
    assert "TensorRT" in candidates
    assert "ブラックウェル" in candidates
    # Stopwords and plain sentence-initial words are excluded.
    assert "Today" not in candidates
    assert "コメント" not in candidates

    out_path = tmp_path / "glossary_term_candidates.json"
    collector = TermCandidateCollector(
        known_terms=["TensorRT"],
        persist_path=out_path,
        flush_every=2,
    )
    collector.record_pair("We tested Blackwell and TensorRT", "我們測試了 Blackwell 和 TensorRT")
    collector.record_pair("New Blackwell GPU is fast", "新的布萊克威爾 GPU 很快")

    snap = collector.snapshot(min_count=2)
    assert [row["term"] for row in snap] == ["Blackwell"]
    assert snap[0]["count"] == 2
    assert len(snap[0]["examples"]) == 2

    # Persisted file is valid JSON and excludes known terms.
    disk = json.loads(out_path.read_text(encoding="utf-8"))
    persisted_terms = [row["term"] for row in disk["records"]]
    assert "Blackwell" in persisted_terms
    assert "TensorRT" not in persisted_terms
