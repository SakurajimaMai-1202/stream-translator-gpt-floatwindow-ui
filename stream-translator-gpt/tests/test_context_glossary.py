from types import SimpleNamespace

import pytest

from stream_translator_gpt.context_glossary import (
    ContextTermRule, SessionContextTracker, detect_active_context,
    resolve_contextual_terms as resolve,
)
from stream_translator_gpt.hy_mt3 import TermIndex, select_terms


FPS = ("敵が見えた", "アーマー割った", "リロード中")
SOURCE = "チームでピークしてサーマル"
EXPECTED = {"ピーク": "探頭", "チーム": "小隊", "サーマル": "熱顯像"}


def test_source_evidence():
    assert detect_active_context(FPS).active_context == "fps"
    assert resolve(SOURCE, FPS) == EXPECTED
    assert detect_active_context(["敵"], "武器").active_context == "fps"
    assert detect_active_context(["雑談と配信"]).active_context == "vtuber"
    assert detect_active_context(["敵と武器", "ボスと魔法"]).active_context is None
    for lines in (["今日はいい天気だね"], ["敵"] * 10, list(FPS) + ["雨"] * 8):
        assert detect_active_context(lines).active_context is None
        assert resolve(SOURCE, lines) == {}
    assert detect_active_context(FPS, window=0).active_context is None


def test_precedence_and_aliases():
    session = {"ぴーく": "探身"}
    assert resolve("ピーク", FPS, session_glossary=session) == {"ピーク": "探身"}
    for key in ("ピーク", "ﾋﾟｰｸ", "ぴーく"):
        personal = {key: "高峰"}
        assert resolve("ピーク", FPS, existing_hits=personal, session_glossary=session) == {}
        assert personal == {key: "高峰"}
    assert resolve("デバフ", FPS, existing_hits={"でばふ": "弱化"}) == {}
    assert resolve("デバフ", FPS, session_glossary={"バフ": "強化"}) == {"バフ": "強化"}


def test_spans_defaults_and_limit():
    assert resolve("デバフとヘイト", ["ボスと魔法"]) == {"デバフ": "減益", "ヘイト": "仇恨"}
    rule = ContextTermRule("AP", "點數", {"fps": "穿甲"})
    assert resolve("MAP AP_1", (), rules=[rule]) == {}
    assert resolve("apを", (), rules=[rule]) == {"ap": "點數"}
    assert resolve(SOURCE, FPS, limit=0) == {}
    assert resolve(SOURCE, FPS, limit=1, session_glossary={"チーム": "隊伍"}) == {"チーム": "隊伍"}


def test_tracker():
    tracker = SessionContextTracker(ttl_turns=2)
    tracker.update("敵")
    tracker.update("武器")
    for _ in range(2):
        assert tracker.update("今日は晴れ").active_context == "fps"
    assert tracker.update("雨").active_context is None
    tracker.update("敵と武器")
    tracker.reset()
    assert tracker.active_context is None
    assert tracker.update("敵").active_context is None


def test_selection():
    def select(personal=None, limit=20, repair=False, protected=(), **options):
        settings = SimpleNamespace(max_terms=limit, context_window=8, max_context_chars=200)
        return select_terms(TermIndex(personal or {}), SOURCE, FPS, settings, repair,
                            protected, **options)

    enabled = {"contextual_disambiguation": True}
    assert select() == ({}, {})
    assert select(**enabled) == (EXPECTED, {})
    assert select(repair=True, session_glossary=EXPECTED, **enabled) == ({}, {})
    assert select(context_rules=(), **enabled) == ({}, {})
    assert "ピーク" not in select(protected=["ピーク"], **enabled)[0]
    hits, background = select({"ぴーく": "高峰", "敵": "敵人"}, limit=2,
                              session_glossary={"ピーク": "探身", "チーム": "隊伍"}, **enabled)
    assert hits == {"ピーク": "高峰", "チーム": "隊伍"}
    assert background == {}
    assert select({"敵": "敵人"}, limit=4, **enabled) == (EXPECTED, {"敵": "敵人"})


def test_selection_reads_session_context():
    tracker = SessionContextTracker()
    tracker.update("敵と武器")
    assert select_terms(TermIndex({}), SOURCE, (), None, False, (),
                        contextual_disambiguation=True, context_tracker=tracker) == (EXPECTED, {})
    tracker.reset()
    assert resolve(SOURCE, FPS, context_tracker=tracker) == {}


def test_negative_ttl():
    with pytest.raises(ValueError, match="ttl_turns"):
        SessionContextTracker(ttl_turns=-1)


def test_weak_tie_counts_as_quiet_turn():
    tracker = SessionContextTracker(ttl_turns=2)
    tracker.update("敵")
    tracker.update("武器")
    tracker.update("ボス")
    result = tracker.update("雨")
    assert result.scores["fps"] == result.scores["rpg"] == 1
    assert result.active_context == "fps"
    assert tracker.update("晴れ").active_context is None


def test_fps_indicator_overlap():
    scores = detect_active_context([], "回復薬").scores
    assert scores["rpg"] == 1
    assert scores["fps"] == 0
    assert detect_active_context([], "ダウンロード").scores["fps"] == 0
    assert detect_active_context([], "ダウンロード後にダウン").scores["fps"] == 1
