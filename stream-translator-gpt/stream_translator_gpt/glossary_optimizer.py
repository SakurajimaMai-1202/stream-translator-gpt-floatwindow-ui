"""Automatic glossary optimization helpers:
1. GlossaryHitTracker: tracks term hit frequency/recency so high-frequency terms
   stay prioritized when max_terms budgets are tight.
2. TermCandidateCollector: collects recurring unrecorded proper nouns (katakana
   terms and English product/tech names) along with source/translation examples
   for user review — never mutating the glossary automatically.
"""
from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import unicodedata
from typing import Iterable, Mapping


def _fold_term(text: str) -> str:
    value = unicodedata.normalize("NFKC", str(text or "")).strip()
    value = "".join(chr(ord(c) - 0x60) if "\u30a1" <= c <= "\u30f6" else c for c in value)
    return re.sub(r"\s+", " ", value).casefold()


class GlossaryHitTracker:
    """Thread-safe tracker of glossary term hit frequency and recency."""

    def __init__(self, *, max_entries: int = 2048) -> None:
        self._lock = threading.Lock()
        self._max_entries = max(32, int(max_entries))
        self._seq = 0
        self._stats: OrderedDict[str, tuple[int, int]] = OrderedDict()

    def record_hits(self, terms: Mapping[str, str] | Iterable[str]) -> None:
        keys = list(terms.keys()) if isinstance(terms, Mapping) else list(terms)
        if not keys:
            return
        with self._lock:
            for raw in keys:
                folded = _fold_term(raw)
                if not folded:
                    continue
                self._seq += 1
                prev_count, _ = self._stats.get(folded, (0, 0))
                self._stats[folded] = (prev_count + 1, self._seq)
                self._stats.move_to_end(folded)
            while len(self._stats) > self._max_entries:
                self._stats.popitem(last=False)

    def score(self, term: str) -> tuple[int, int]:
        folded = _fold_term(term)
        if not folded:
            return (0, 0)
        with self._lock:
            return self._stats.get(folded, (0, 0))

    def reset(self) -> None:
        with self._lock:
            self._stats.clear()
            self._seq = 0


_KATAKANA_CANDIDATE_RE = re.compile(r"[ァ-ヶー]{3,16}")
_ENGLISH_CANDIDATE_RE = re.compile(
    r"\b(?:"
    r"[A-Z]{2,}[0-9A-Za-z-]*(?:\s+[0-9]{2,}[A-Za-z]*)?"  # Acronyms / SKUs: GPU, DLSS, RTX 5090, NVLink
    r"|[A-Z][a-z]+[A-Z][A-Za-z0-9-]*"  # CamelCase: TensorRT, ProMotion, OpenAI
    r"|[A-Z][0-9]+(?:\s+(?:Pro|Max|Ultra|Mini|Plus|Air))?"  # Chip SKUs: M4, M4 Max, B200
    r"|[A-Z][a-z]{3,}"  # Capitalized proper word: Blackwell, Hololive
    r")\b"
)

_KATAKANA_STOPWORDS = frozenset({
    "コメント", "カメラ", "ゲーム", "テレビ", "アニメ", "ライン", "スタート",
    "ニュース", "メール", "スマホ", "パソコン", "インターネット", "チャンネル",
    "ボタン", "レベル", "ポイント", "タイミング", "イメージ", "パターン",
    "システム", "データ", "サイズ", "タイプ", "テスト", "チェック", "セット",
    "リアクション", "メッセージ", "タイトル", "メンバー", "リスナー",
    "ありがとう", "おはよう", "こんばんは", "よろしく", "めっちゃ", "やっぱり",
    # Common everyday loanwords (not proper nouns)
    "ライブ", "ネタバレ", "アイテム", "ストーリー", "ストーリ", "リメイク",
    "パーティー", "パーティ", "セトリ", "グッズ", "プレイ", "クリア",
    "スイッチ", "バックミラー", "バックミラ", "ランキング", "イベント",
    "コラボ", "ガチャ", "アーカイブ", "スケジュール", "テンション",
    "バージョン", "シリーズ", "キャラ", "キャラクター", "マンガ", "ラジオ",
    "スタジオ", "ステージ", "チケット", "アルバム", "シングル", "リリース",
    "デビュー", "ツアー", "コンサート", "トーク", "コーナー", "テーマ",
    "エピソード", "シーン", "ラスト", "ベスト", "トップ", "メイン", "サブ",
    "フリー", "リアル", "ネット", "アプリ", "ソフト", "ハード", "モード",
    "マップ", "チーム", "ランク", "マッチ", "スコア", "ダメージ", "スキル",
    "ステータス", "ビルド", "ルート", "リボン", "カバー", "ゲスト",
    "グッズ", "グッズ", "プラン", "ルール", "グループ", "スタッフ",
    "マイク", "ヘッドホン", "モニター", "キーボード", "マウス", "コントローラー",
})

_ENGLISH_STOPWORDS = frozenset({
    "the", "this", "that", "these", "those", "there", "their", "they",
    "what", "when", "where", "which", "while", "with", "from", "have",
    "will", "would", "could", "should", "just", "very", "more", "most",
    "some", "many", "much", "good", "great", "best", "well", "really",
    "here", "about", "after", "before", "because", "through", "first",
    "second", "third", "today", "thank", "thanks", "welcome", "everyone",
    "hello", "please", "sorry", "okay", "right", "now", "then", "also",
    "into", "over", "only", "still", "even", "back", "down", "make",
    "take", "come", "know", "think", "look", "want", "need", "like",
    "time", "year", "years", "people", "world", "going", "actually",
})


def extract_term_candidates(text: str) -> list[str]:
    """Extract high-signal proper-noun / tech-term candidates from a sentence."""
    if not text or not text.strip():
        return []
    found: list[str] = []
    seen: set[str] = set()

    for match in _KATAKANA_CANDIDATE_RE.finditer(text):
        token = match.group(0).lstrip("ー")
        if len(token) < 3 or token in _KATAKANA_STOPWORDS:
            continue
        folded = _fold_term(token)
        if folded not in seen:
            seen.add(folded)
            found.append(token)

    for match in _ENGLISH_CANDIDATE_RE.finditer(text):
        token = match.group(0).strip()
        if len(token) < 2 or len(token) > 32:
            continue
        lower = token.lower()
        if lower in _ENGLISH_STOPWORDS:
            continue
        # Skip plain sentence-initial single capitalized words when all-lowercase
        # except first char and at position 0 (reduces common English word noise).
        if match.start() == 0 and " " not in token and token[0].isupper() and token[1:].islower():
            continue
        folded = _fold_term(token)
        if folded not in seen:
            seen.add(folded)
            found.append(token)

    return found


class TermCandidateCollector:
    """Collects recurring unrecorded proper nouns with source/translation examples."""

    def __init__(
        self,
        *,
        known_terms: Iterable[str] = (),
        persist_path: str | Path | None = None,
        flush_every: int = 5,
        max_candidates: int = 200,
    ) -> None:
        self._lock = threading.Lock()
        self._known = {_fold_term(term) for term in known_terms if _fold_term(term)}
        self._persist_path = Path(persist_path) if persist_path else None
        self._flush_every = max(1, int(flush_every))
        self._max_candidates = max(20, int(max_candidates))
        self._updates_since_flush = 0
        self._records: dict[str, dict] = {}
        if self._persist_path is not None:
            self._load_existing()

    def _load_existing(self) -> None:
        if self._persist_path is None:
            return
        try:
            payload = json.loads(self._persist_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(payload, dict):
            return
        for row in payload.get("records") or []:
            if not isinstance(row, dict):
                continue
            term = str(row.get("term") or "").strip()
            folded = _fold_term(term)
            if not folded or folded in self._known:
                continue
            try:
                count = int(row.get("count", 0))
            except (TypeError, ValueError):
                continue
            if count <= 0:
                continue
            self._records[folded] = {
                "term": term,
                "count": count,
                "examples": list(row.get("examples") or [])[:3],
                "last_seen": str(row.get("last_seen") or ""),
            }

    def record_pair(self, source: str, translated: str) -> list[str]:
        candidates = extract_term_candidates(source)
        if not candidates:
            return []
        now = datetime.now(timezone.utc).isoformat()
        recorded: list[str] = []
        should_flush = False
        with self._lock:
            for term in candidates:
                folded = _fold_term(term)
                if not folded or folded in self._known:
                    continue
                entry = self._records.get(folded)
                if entry is None:
                    entry = {"term": term, "count": 0, "examples": [], "last_seen": now}
                    self._records[folded] = entry
                entry["count"] += 1
                entry["last_seen"] = now
                if source and len(entry["examples"]) < 3:
                    pair = {"source": source.strip()[:160], "translated": (translated or "").strip()[:160]}
                    if not any(ex.get("source") == pair["source"] for ex in entry["examples"]):
                        entry["examples"].append(pair)
                recorded.append(term)
            if len(self._records) > self._max_candidates:
                ordered = sorted(
                    self._records.items(),
                    key=lambda kv: (kv[1]["count"], kv[1]["last_seen"]),
                    reverse=True,
                )[: self._max_candidates]
                self._records = dict(ordered)
            if recorded and self._persist_path is not None:
                self._updates_since_flush += 1
                if self._updates_since_flush >= self._flush_every:
                    self._updates_since_flush = 0
                    should_flush = True
        if should_flush:
            self.flush()
        return recorded

    def snapshot(self, *, min_count: int = 2) -> list[dict]:
        with self._lock:
            rows = [
                {
                    "term": row["term"],
                    "count": row["count"],
                    "examples": list(row["examples"]),
                    "last_seen": row["last_seen"],
                }
                for row in self._records.values()
                if row["count"] >= min_count
            ]
        rows.sort(key=lambda r: (r["count"], r["last_seen"]), reverse=True)
        return rows

    def flush(self) -> None:
        if self._persist_path is None:
            return
        with self._lock:
            records = sorted(
                self._records.values(),
                key=lambda r: (r["count"], r["last_seen"]),
                reverse=True,
            )[: self._max_candidates]
        payload = {
            "version": 1,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "records": records,
        }
        try:
            self._persist_path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self._persist_path.parent,
                prefix=".term-candidates-",
                delete=False,
            ) as tmp:
                tmp_path = Path(tmp.name)
                json.dump(payload, tmp, ensure_ascii=False, indent=2)
            try:
                os.replace(tmp_path, self._persist_path)
            finally:
                tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
