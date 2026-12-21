from queue import SimpleQueue

import numpy as np
import pytest

from stream_translator_gpt.common import TranslationTask
from stream_translator_gpt.ja_boundary import BoundaryDecision, decide_japanese_boundary
from stream_translator_gpt.subtitle_segmenter import SubtitleSegmenter


@pytest.mark.parametrize('left,right', [
    ('ちょっと待って', 'はい'), ('こっち来て', '了解'), ('撃って', 'うん'),
    ('大丈夫？', 'うん'), ('行くの？', 'いや'), ('見てください。', 'OK！'),
    ('行こう', 'わかった。'), ('お願い', 'いいよ'),
])
def test_dialogue(left, right):
    assert decide_japanese_boundary(left, right, 150) == BoundaryDecision(
        'SPLIT', 'dialogue_command_or_question_reply')


@pytest.mark.parametrize('gap,boundary,pause,expected', [
    (None, None, None, 'SPLIT'), (30, None, 300, 'DEFAULT'),
    (79, None, 150, 'DEFAULT'), (80, None, 150, 'SPLIT'), (80, None, None, 'DEFAULT'),
    (149, None, None, 'DEFAULT'), (100, None, 150, 'SPLIT'),
    (None, 'max_length', None, 'DEFAULT'), (None, 'adaptive_pause', None, 'DEFAULT'),
    (None, 'max_length', 200, 'SPLIT'), (200, 'adaptive_pause', None, 'SPLIT'),
])
def test_pause(gap, boundary, pause, expected):
    assert decide_japanese_boundary('待って', 'はい', gap, boundary, pause).decision == expected


@pytest.mark.parametrize('left,right', [
    ('武器も', '弾も'), ('武器も弾も', '持ってない'), ('食べたり', '飲んだり'),
    ('食べたり飲んだり、', 'してない。'), ('弾が。', 'ない'), ('それを，', 'します'),
])
def test_shared_predicate(left, right):
    assert decide_japanese_boundary(left, right) == BoundaryDecision(
        'MERGE', 'shared_predicate_or_parallel_clause')


@pytest.mark.parametrize('left,right', [
    ('Wait', 'OK'), ('等一下', '好的'), (' ', 'はい'), ('見て', ''),
])
def test_fast_path(left, right):
    assert decide_japanese_boundary(left, right) == BoundaryDecision(
        'DEFAULT', 'non_japanese_or_empty')


@pytest.mark.parametrize('left,right', [
    ('待って', 'はいって言ってから'), ('ここに。', 'いる'), ('武器も', 'はい'),
])
def test_no_signal(left, right):
    assert decide_japanese_boundary(left, right, 200) == BoundaryDecision(
        'DEFAULT', 'no_strong_signal')


def task(text, start, end):
    result = TranslationTask(np.zeros(1, dtype=np.float32), (start, end))
    result.transcript = text
    return result


def test_dialogue_overrides_incomplete():
    segmenter = SubtitleSegmenter()
    first = task('待って', 0, 1)
    assert not segmenter._is_task_complete(first)
    assert not segmenter._can_merge(first, task('はい', 1.2, 2))
    assert segmenter._can_merge(first, task('はい', 1.03, 2))
    assert not segmenter._can_merge(task('終わった。', 0, 1), task('次', 1.2, 2))


@pytest.mark.parametrize('start,end,reset,expected', [
    (1.5, 3, False, True), (1.5, 3, True, False),
    (1.5, 3.1, False, False), (1.6, 3, False, False),
])
def test_merge_limits(start, end, reset, expected):
    segmenter = SubtitleSegmenter(assembler_gap_threshold=0.5, assembler_max_duration=3)
    first = task('武器も弾も', 0, 1)
    second = task('持ってない', start, end)
    second.reset_context = reset
    assert segmenter._can_merge(first, second) is expected


def test_merge_overrides_completion(monkeypatch):
    segmenter = SubtitleSegmenter()
    monkeypatch.setattr(segmenter, '_is_task_complete', lambda task: True)
    assert segmenter._can_merge(task('弾が。', 0, 1), task('ない', 1.2, 2))


@pytest.mark.parametrize('reply', [
    '「はい」', '『うん』', '（了解）', '(OK)', 'はーい', 'はいはい', 'うんうん',
    'おっけー', '了解です', 'そうですね', '大丈夫', 'ごめんね', 'ありがと',
    'ありがとうございます', 'りょ', 'はい、了解', 'うん、行く', 'いや、無理',
])
def test_reply_variants(reply):
    assert decide_japanese_boundary('行くの', reply, 150).decision == 'SPLIT'


@pytest.mark.parametrize('left', ['だって', 'それで', '何か', '雨が降って'])
def test_connector(left):
    assert decide_japanese_boundary(left, 'うん', 150).decision == 'DEFAULT'


@pytest.mark.parametrize('right', ['し', 'や', 'も'])
def test_single_character(right):
    assert decide_japanese_boundary('武器も', right).decision == 'DEFAULT'


@pytest.mark.parametrize('punctuated,left,right,expected', [
    (False, '武器も', '持ってない', ['武器も、持ってない']),
    (True, '武器も。', '持ってない。', ['武器も持ってない。']),
    (False, 'ちょっと待って', 'はい', ['ちょっと待って', 'はい']),
    (True, 'ここに。', 'いる', ['ここに。', 'いる']),
    (False, '武器も', 'や', ['武器も', 'や']),
])
def test_loop(punctuated, left, right, expected):
    incoming, outgoing = SimpleQueue(), SimpleQueue()
    incoming.put(task(left, 0, 1))
    incoming.put(task(right, 1.15, 2))
    incoming.put(None)
    SubtitleSegmenter(emits_punctuation=punctuated).loop(incoming, outgoing)
    assert [item.transcript for item in iter(outgoing.get_nowait, None)] == expected
