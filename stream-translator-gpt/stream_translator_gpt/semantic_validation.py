"""Conservative semantic checks for Japanese captions translated into Chinese."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Sequence


@dataclass(frozen=True)
class SemanticCheckResult:
    code: str
    reason: str
    severity: str = "warning"


_NUM = r"(?:[0-9零〇一二兩两三四五六七八九十百千萬万]+)"
_COUNT = re.compile(
    rf"(?<![0-9.,千万])({_NUM})\s*(?:人(?!前)|部隊|チーム|スクワッド|個|発|回|秒|分|枚|本|体|匹|軒|台|円|%)"
)
_REMAINING = re.compile(rf"(?:あと|残り)\s*{_NUM}\s*(?:部隊|人(?!前)|チーム|スクワッド|個|発|秒|分)")
_RANK = re.compile(rf"第\s*{_NUM}\s*[名隊队個个位組组]")
_IDIOMS = re.compile(r"一応|一緒|一番|一人前|一瞬|一生|一日中|ちょっと|万が一|一つも|二つ返事|十中八九")
_POSITIVE = re.compile(
    r"悪くない|(?:問題|関係|仕方)が?ない|間違いない|しょうがない|かもしれ(?:ない|ません)|じゃないか|ではないか|しかない|に違いない"
    r"|危ない|少ない|つまらない|こないだ|ないしょ|もったいない|せつない|すごくない(?=$|[?？])"
    r"|ないと(?!思|言|聞)|ませんか|(?:違う|ちがう)人|無理やり|^いや(?:、|あ|ー)"
)
_NEGATIVE = re.compile(r"ない|なかった|ません(?:でした)?|無理|やめろ|やめて|ダメ|だめ|違う|ちがう|いいえ|(?:^|[\s、。])いや(?=$|[\s、。!?])")
_ZH_NEGATIVE = re.compile(r"[不沒没無无勿錯错]|(?<!特)[別别](?!人)|未(?!來|来)|非(?!常)|算了|拒[絕绝]|放[棄弃]")
_REPLIES = set("はい うん ええ いや いいえ 了解 オッケー ok そう 違う なるほど わかった いいよ だめ ありがとう ごめん".split())
_DIGITS = str.maketrans("零〇一二兩两三四五六七八九", "0012223456789")
_UNITS = re.compile(r"(?:(\d?)千)?0*(?:(\d?)百)?0*(?:(\d?)十)?(\d?)")
_VARIANTS = str.maketrans("臺灣龍馬貓櫻華葉風雲愛羅蘭爾絲亞麗樂寶東國學長門隊", "台湾龙马猫樱华叶风云爱罗兰尔丝亚丽乐宝东国学长门队")


def _number(token: str) -> str:
    digits = token.translate(_DIGITS)
    if digits.isdigit():
        return digits.lstrip("0") or "0"
    if "萬" in digits or "万" in digits:
        high, low = digits.replace("萬", "万").split("万", 1)
        if "万" in low:
            return token
        high, low = _number(high or "1"), _number(low or "0")
        if high.isdigit() and low.isdigit():
            return high + low.zfill(4) if high != "0" else low
        return token
    match = _UNITS.fullmatch(digits)
    if not match:
        return token
    # An omitted coefficient means one (十二), an absent unit means zero.
    thousands, hundreds, tens, ones = match.groups(default="0")
    return str(1000 * int(thousands or "1") + 100 * int(hundreds or "1") + 10 * int(tens or "1") + int(ones or "0"))


def _han(text: str) -> str:
    return re.sub(r"[^\u3400-\u9fff]", "", text)


def valid_text_pairs(entries):
    if isinstance(entries, Sequence):
        for pair in entries:
            if isinstance(pair, (list, tuple)) and len(pair) == 2 and all(isinstance(v, str) for v in pair):
                yield pair


def _expanded(output, history):
    chars = _han(output)
    if len(chars) >= 15:
        return True
    if len(chars) < 12 or not isinstance(history, Sequence) or not history:
        return False
    recent = " ".join(_han(part or "") for pair in valid_text_pairs(history[-1:]) for part in pair)
    return any(chars[i:i + 5] in recent for i in range(len(chars) - 4))


def _fold(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold().translate(_VARIANTS)


def check_semantic_consistency(
    source_text: str,
    translation: str,
    *,
    fixed_terms: Sequence[tuple[str, str]] = (),
    history: Sequence[tuple[str, str]] = (),
) -> tuple[SemanticCheckResult, ...]:
    source = unicodedata.normalize("NFKC", source_text or "").strip()
    output = unicodedata.normalize("NFKC", translation or "").strip()
    if not source or not output:
        return ()

    results = []
    quantities = _IDIOMS.sub(" ", source)
    remaining = _REMAINING.search(quantities)
    if remaining and _RANK.search(output) and not re.search(r"剩|再|[還还][有差要]", output):
        results.append(SemanticCheckResult("quantity_role_mismatch", remaining.group()))
    elif counted := _COUNT.findall(quantities):
        expected = {_number(n) for n in counted}
        numeric_output = re.sub(r"一(?:起|些|樣|样|點|点|直|定|下|切|般)", " ", output)
        if re.search(r"(?<![\d.,])50\s*%", quantities):
            numeric_output = re.sub(r"一半|五成", " 50 ", numeric_output)
        actual = {_number(n) for n in re.findall(_NUM, numeric_output)}
        if actual and not expected.issubset(actual):
            results.append(SemanticCheckResult("number_mismatch", ", ".join(sorted(expected - actual))))

    negative = _NEGATIVE.search(_POSITIVE.sub(" ", source))
    if negative and _han(output) and not _ZH_NEGATIVE.search(output):
        results.append(SemanticCheckResult("negation_mismatch", negative.group().strip()))

    reply = source.strip(" 。、,.!?…~「」").casefold()
    if reply in _REPLIES and _expanded(output, history):
        results.append(SemanticCheckResult("short_answer_expansion", reply))

    if fixed_terms:
        folded_source, folded_output = _fold(source), _fold(output)
        missing = dict.fromkeys(
            target for term, target in valid_text_pairs(fixed_terms)
            if term and target and _fold(term) in folded_source and _fold(target) not in folded_output
        )
        results.extend(SemanticCheckResult("protected_name_missing", term) for term in missing)
    return tuple(results)
