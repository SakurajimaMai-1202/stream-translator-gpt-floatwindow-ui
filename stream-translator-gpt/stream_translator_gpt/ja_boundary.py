"""Pairwise Japanese subtitle decisions, independent of assembler state."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class BoundaryDecision:
    decision: Literal["SPLIT", "MERGE", "DEFAULT"]
    reason: str


_KANA = re.compile(r'[ぁ-ゖァ-ヺーｦ-ﾝ]')
_TERMINALS = '。！？!?…．.'
_PUNCT = _TERMINALS + '、，,」』”’）)]'
_REPLIES = frozenset(
    'はい うん ええ りょうかい 了解 オッケー OK わかった 分かった わかりました '
    'いいよ いいです だめ ダメ いや いいえ 違う ちがう そう そうだね なるほど '
    'ありがとう ごめん おけ はーい はいはい うんうん おっけー 了解です そうですね '
    '大丈夫 ごめんね ありがと ありがとうございます りょ'.split()
)
_PROMPT = ('ですか', 'ますか', 'かな', 'の', 'だね', 'よね', 'てね',
           '待って', '来て', '見て', '撃って', '教えて', '助けて', '呼んで', '急いで', 'てください', 'てくれ', 'てほしい',
           'しろ', 'せよ', 'なよ', 'ちょうだい', 'お願い', '行こう', 'しよう')
_PARALLEL = ('も', 'や', 'とか', 'たり', 'だり', 'し', 'ながら')
_INCOMPLETE = _PARALLEL + ('のに', 'けど', 'けれど', 'て', 'で', 'を', 'が', 'は', 'に', 'へ', 'と')
_PREDICATE = ('ない', 'なかった', 'ません', 'ませんでした', 'ある', 'いる',
              'する', 'した', 'します', 'できる')
_DEFAULT = BoundaryDecision('DEFAULT', 'no_strong_signal')


_TENTATIVE = ('も', 'や', 'とか', 'たり', 'だり', 'ながら', 'を', 'が')
_COMPLETE_SHORT = frozenset(('こんにちは', 'こんばんは', 'ちょっと', 'もっと', 'ずっと', 'きっと'))


def is_japanese_incomplete_clause(text: str) -> bool:
    text = (text or '').strip()
    tail = text.rstrip(_PUNCT).rstrip()
    if not _KANA.search(tail) or tail in _COMPLETE_SHORT:
        return False
    ending = text[len(tail):]
    if any(mark in ending for mark in _TERMINALS):
        return ending == '。' and tail.endswith(_TENTATIVE)
    return tail.endswith(_INCOMPLETE)


def decide_japanese_boundary(
    previous_text: str,
    current_text: str,
    gap_ms: float | None = None,
    audio_boundary: str | None = None,
    pause_evidence: float | None = None,
) -> BoundaryDecision:
    previous = (previous_text or '').strip()
    current = (current_text or '').strip()
    if not previous or not current or not (_KANA.search(previous) or _KANA.search(current)):
        return BoundaryDecision('DEFAULT', 'non_japanese_or_empty')

    left = previous.rstrip(_PUNCT).rstrip()
    right = current.strip('「『（(' + _PUNCT + ' ').strip()
    if right.upper() in _REPLIES or (
        len(right) <= 10 and right.startswith(('はい、', 'うん、', 'いや、'))
    ):
        if gap_ms is not None and gap_ms < 80:
            return _DEFAULT
        # A forced cut alone does not establish a speaker pause.
        paused = (pause_evidence or 0) >= 150 or (gap_ms or 0) >= 150
        if gap_ms is None and audio_boundary not in ('max_length', 'adaptive_pause'):
            paused = True
        ending = previous[len(left):]
        if paused and (left.endswith(_PROMPT) or '?' in ending or '？' in ending):
            return BoundaryDecision('SPLIT', 'dialogue_command_or_question_reply')
        return _DEFAULT

    if (is_japanese_incomplete_clause(previous) and len(right) >= 2
            and right.endswith(_PARALLEL + _PREDICATE)):
        return BoundaryDecision('MERGE', 'shared_predicate_or_parallel_clause')
    return _DEFAULT
