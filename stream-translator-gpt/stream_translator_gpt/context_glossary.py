"""Source-only context detection and opt-in caption terminology."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping, Sequence


@dataclass(frozen=True)
class ContextTermRule:
    source: str
    default: str | None
    contexts: Mapping[str, str]

    def __post_init__(self):
        object.__setattr__(self, "contexts", MappingProxyType(dict(self.contexts)))


@dataclass(frozen=True)
class ContextProfile:
    name: str
    indicators: tuple[str, ...]
    min_hits: int = 2

    def __post_init__(self):
        object.__setattr__(self, "indicators", tuple(self.indicators))


@dataclass(frozen=True)
class ContextDetection:
    active_context: str | None
    scores: Mapping[str, int]

    def __post_init__(self):
        object.__setattr__(self, "scores", MappingProxyType(dict(self.scores)))


DEFAULT_CONTEXT_PROFILES = (
    ContextProfile("fps", (
        "射線", "敵", "アーマー", "撃つ", "リロード", "ウルト", "ダウン", "リング",
        "シールド", "ヘッドショット", "部隊", "スクワッド", "弾", "武器")),
    ContextProfile("rpg", (
        "ボス", "レベル", "装備", "クエスト", "スキル", "回復薬", "ダンジョン",
        "魔法", "パーティー", "経験値", "クラフト")),
    ContextProfile("vtuber", (
        "スパチャ", "配信", "リスナー", "コラボ", "メン限", "歌枠", "雑談",
        "アーカイブ", "切り抜き")),
)

DEFAULT_CONTEXT_RULES = (
    ContextTermRule("ピーク", None, {"fps": "探頭"}),
    ContextTermRule("サーマル", None, {"fps": "熱顯像"}),
    ContextTermRule("チーム", None, {"fps": "小隊"}),
    ContextTermRule("射線", None, {"fps": "火線"}),
    ContextTermRule("ピン", None, {"fps": "標點"}),
    ContextTermRule("カバー", None, {"fps": "掩護"}),
    ContextTermRule("ヘイト", None, {"rpg": "仇恨", "fps": "仇恨"}),
    ContextTermRule("バフ", None, {"rpg": "增益", "fps": "增益"}),
    ContextTermRule("デバフ", None, {"rpg": "減益", "fps": "減益"}),
)


_INDICATOR_EXCLUSIONS = {
    "敵": ("素敵",),
    "弾": ("弾き語り", "弾く", "弾け"),
    "ダウン": ("ダウンロード", "カウントダウン"),
    "リング": ("イヤリング", "ペアリング", "ヒーリング"),
}


def _matches_indicator(word: str, line: str) -> bool:
    if not word:
        return False
    for excluded in _INDICATOR_EXCLUSIONS.get(word, ()):
        line = line.replace(excluded, " ")
    return word in line


def detect_active_context(previous_sources: Sequence[str], current_source: str = "", *,
                          profiles=DEFAULT_CONTEXT_PROFILES, window: int = 8) -> ContextDetection:
    """Count each literal indicator once, never joining across utterances."""
    recent = list(previous_sources[-window:]) if window > 0 else []
    if current_source:
        recent.append(current_source)
    scores = {
        p.name: sum(1 for word in set(p.indicators)
                    if any(_matches_indicator(word, line) for line in recent))
        for p in profiles
    }
    best = max(scores.values(), default=0)
    leaders = [p for p in profiles if scores[p.name] == best]
    active = None
    if len(leaders) == 1 and best >= leaders[0].min_hits:
        active = leaders[0].name
    return ContextDetection(active, scores)


class SessionContextTracker:
    """Hold a confirmed context for ttl_turns quiet turns, clearing on a qualifying tie."""

    def __init__(self, ttl_turns: int = 10, *, profiles=DEFAULT_CONTEXT_PROFILES):
        if ttl_turns < 0:
            raise ValueError("ttl_turns must be non-negative")
        self._history = deque(maxlen=ttl_turns)
        self._profiles = tuple(profiles)
        self.reset()

    def reset(self) -> None:
        self._history.clear()
        self._quiet = 0
        self.active_context = None

    def update(self, source: str) -> ContextDetection:
        result = detect_active_context(
            tuple(self._history), source, profiles=self._profiles, window=len(self._history))
        self._history.append(source)
        best = max(result.scores.values(), default=0)
        tied = best > 0 and sum(
            result.scores[p.name] == best and best >= p.min_hits for p in self._profiles
        ) > 1
        if result.active_context and any(
            _matches_indicator(word, source) for p in self._profiles if p.name == result.active_context
            for word in p.indicators
        ):
            self._quiet = 0
        elif self.active_context and not tied:
            self._quiet += 1
            if self._quiet <= self._history.maxlen:
                return ContextDetection(self.active_context, result.scores)
        self.active_context = result.active_context
        return result


def resolve_contextual_terms(
    source: str, previous_sources: Sequence[str], *,
    existing_hits: Mapping[str, str] | None = None,
    session_glossary: Mapping[str, str] | None = None,
    context_tracker: SessionContextTracker | None = None,
    rules: Sequence[ContextTermRule] = DEFAULT_CONTEXT_RULES,
    profiles=DEFAULT_CONTEXT_PROFILES, limit: int = 20, protected: Sequence[str] = (),
) -> dict[str, str]:
    """Return only additions. Each higher tier reserves its matches before the next."""
    if limit <= 0:
        return {}
    # Delay the import because hy_mt3 also exposes this resolver via select_terms.
    from .hy_mt3 import TermIndex, _fold

    existing_hits = existing_hits or {}
    reserved = list(protected)
    blocked = {_fold(key.strip()) for key in existing_hits}
    # Standalone callers may supply canonical keys instead of source spellings.
    reserved.extend(TermIndex(dict.fromkeys(existing_hits, "_")).match(source, len(source)))
    additions = {}

    def add_matches(terms):
        candidates = {k: v for k, v in terms.items() if _fold(k.strip()) not in blocked}
        matches = TermIndex(candidates).match(source, limit - len(additions), reserved)
        additions.update(matches)
        reserved.extend(matches)
        blocked.update(_fold(key) for key in matches)

    if session_glossary:
        add_matches(dict(session_glossary))
    if len(additions) < limit and rules:
        active = (
            context_tracker.active_context if context_tracker is not None
            else detect_active_context(previous_sources, source, profiles=profiles).active_context
        )
        terms = {}
        for rule in rules:
            target = rule.contexts.get(active, rule.default) if active else rule.default
            if target is not None:
                terms[rule.source] = target
        add_matches(terms)
    return additions
