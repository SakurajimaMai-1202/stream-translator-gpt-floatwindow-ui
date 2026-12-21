"""Hy-MT3 native user prompts and literal, span-aware term selection."""
from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from typing import Mapping

from .context_glossary import DEFAULT_CONTEXT_RULES, SessionContextTracker, resolve_contextual_terms
from .hy_mt3_languages import language_name
from .qwen3_asr_postprocess import is_traditional_chinese_target


def _fold(text):
    text = unicodedata.normalize("NFKC", text).casefold()
    return "".join(chr(ord(c) - 96) if "ァ" <= c <= "ヶ" else c for c in text)


def _word(c):
    return c.isascii() and (c.isalnum() or c == "_")


class TermIndex:
    """Build once per client. Ambiguous folded aliases require an exact spelling."""

    def __init__(self, glossary):
        self.by_initial = defaultdict(dict)
        for key, target in glossary.items():
            key = str(key).strip()
            if key and target and not any(c in key + target for c in "\r\n"):
                term = _fold(key)
                self.by_initial[term[0]].setdefault(term, {})[key] = target

    def match(self, text, limit, protected=(), hit_scores=None):
        if limit <= 0:
            return {}
        # Keep offsets even when half-width voiced kana compose or Latin letters expand.
        offsets = {}
        chunks = []
        size = 0
        for part in re.finditer(r".[\u3099\u309a\uff9e\uff9f]*", text, re.S):
            offsets[size] = part.start()
            chunk = _fold(part.group())
            chunks.append(chunk)
            size += len(chunk)
        offsets[size] = len(text)
        folded = "".join(chunks)
        spans = []
        for i in offsets:
            for term, variants in self.by_initial.get(folded[i:i+1], {}).items():
                j = i + len(term)
                if j not in offsets or not folded.startswith(term, i):
                    continue
                if (i and _word(term[0]) and _word(folded[i-1])) or (
                        j < size and _word(term[-1]) and _word(folded[j])):
                    continue
                surface = text[offsets[i]:offsets[j]]
                target = variants.get(surface)
                if target is None:
                    options = set(variants.values())
                    if len(options) != 1:
                        continue
                    target = next(iter(options))
                spans.append((-len(term), offsets[i], offsets[j], surface, target))
        used = set()
        for token in protected:
            if token:
                for m in re.finditer(re.escape(token), text):
                    used.update(range(*m.span()))
        matched_items = []
        seen_keys = set()
        for _, start, end, key, target in sorted(spans):
            if not used.isdisjoint(range(start, end)):
                continue
            used.update(range(start, end))
            if key not in seen_keys:
                seen_keys.add(key)
                matched_items.append((key, target))
                if hit_scores is None and len(matched_items) == limit:
                    break
        if hit_scores is not None and len(matched_items) > limit:
            ranked = sorted(
                enumerate(matched_items),
                key=lambda item: (*hit_scores(item[1][0]), -item[0]),
                reverse=True,
            )[:limit]
            ranked.sort(key=lambda item: item[0])
            matched_items = [pair for _, pair in ranked]
        return dict(matched_items[:limit])


def context_lines(previous, settings):
    if settings is None or not settings.context_window:
        return []
    remaining = settings.max_context_chars
    lines = []
    for line in reversed(previous[-settings.context_window:]):
        line = line.strip()
        if line and len(line) <= remaining:
            lines.append(line)
            remaining -= len(line)
    return lines


def select_terms(index, source, previous, settings, repair, protected, *,
                 contextual_disambiguation: bool = False,
                 session_glossary: Mapping[str, str] | None = None, context_rules=None,
                 context_tracker: SessionContextTracker | None = None,
                 hit_scores=None):
    limit = settings.max_terms if settings else 20
    if contextual_disambiguation and not repair:
        protected = tuple(protected)
    hits = index.match(source, limit, protected, hit_scores=hit_scores)
    if contextual_disambiguation and not repair and len(hits) < limit:
        hits.update(resolve_contextual_terms(
            source, previous, existing_hits=hits, session_glossary=session_glossary,
            context_tracker=context_tracker,
            rules=DEFAULT_CONTEXT_RULES if context_rules is None else context_rules,
            limit=limit - len(hits), protected=protected))
    background = {}
    spare = min(2, limit - len(hits))
    if not repair and spare > 0:
        bg_candidates = []
        bg_seen = set()
        for line in context_lines(previous, settings):
            for key, value in index.match(line, limit, hit_scores=hit_scores).items():
                if key not in hits and key not in bg_seen:
                    bg_seen.add(key)
                    bg_candidates.append((key, value))
                    if hit_scores is None and len(bg_candidates) == spare:
                        return hits, dict(bg_candidates)
        if hit_scores is not None and len(bg_candidates) > spare:
            ranked_bg = sorted(
                enumerate(bg_candidates),
                key=lambda item: (*hit_scores(item[1][0]), -item[0]),
                reverse=True,
            )[:spare]
            ranked_bg.sort(key=lambda item: item[0])
            bg_candidates = [pair for _, pair in ranked_bg]
        background = dict(bg_candidates[:spare])
    return hits, background


def normalize_subtitle(request, text):
    """Correct only explicitly mapped spellings, never arbitrary Japanese names."""
    if not text:
        return text
    if is_traditional_chinese_target(request.target_language):
        variants = {}
        for key, target in request.glossary.items():
            if len(key) > 1 and "姉" in key and key.replace("姉", "姊") == target:
                variants[key] = target
            elif len(target) > 1 and "姊" in target:
                jp_variant = target.replace("姊", "姉")
                if jp_variant != target:
                    variants.setdefault(jp_variant, target)
        if variants:
            protected = set(request.preserve_elements) | set(request.glossary.values())
            tokens = sorted((protected | variants.keys()) - {""}, key=len, reverse=True)
            text = re.sub("|".join(map(re.escape, tokens)),
                          lambda m: m[0] if m[0] in protected else variants[m[0]], text)
    if "\n" not in request.source_text and "\r" not in request.source_text:
        text = re.sub(r"[ \t]*[\r\n]+[ \t\r\n]*", " ", text).strip()
    return text


def native_prompt(request, settings, repair_line, prompt):
    # Retain custom instructions, but avoid repeating the GUI's generated task.
    generated = re.fullmatch(
        r"將以下文本翻譯為.+，注意只需要輸出翻譯後的結果，不要額外解釋|"
        r"Translate the following segment into .+, without additional explanation\.|"
        r"翻譯成繁體中文", prompt)

    target = language_name(request.target_language)
    source = request.source_text
    lines = [] if request.repair else context_lines(request.previous_sources, settings)
    if settings is None and request.previous_original and not request.repair:
        lines = [request.previous_original] if request.previous_original.strip() != source.strip() else []
    blocks = []
    if lines:
        context = list(reversed(lines))
        if request.mt3_context_terms:
            context.append("\n背景术语（仅供理解）：")
            context.extend(f"{k} 翻译成 {v}" for k, v in request.mt3_context_terms.items())
        blocks.append("【背景信息】\n" + "\n".join(context))
    if request.glossary:
        blocks.append("参考下面的翻译：\n" + "\n".join(
            f"{k} 翻译成 {v}" for k, v in request.glossary.items()))
    tasks = [prompt] if prompt and not generated and not request.repair else []
    if settings and not request.repair:
        if settings.style and settings.style_text.strip():
            tasks.append(f"注意翻译的风格要严格符合【{settings.style_text.strip()[:500]}】")
        if settings.preferences.strip():
            tasks.extend(line.strip() for line in settings.preferences[:500].splitlines() if line.strip())
        if request.candidates:
            hints = TermIndex(request.candidates).match(source, settings.max_terms)
            if hints:
                tasks.append("仅供辨别语音识别歧义，切勿强制替换：" +
                             "、".join(f"{k}（可能为{v}）" for k, v in hints.items()))
    if request.repair and request.glossary:
        tasks.append("严格使用参考译名，逐字保留指定字形。")
    if repair_line:
        tasks.append(repair_line)
    if request.preserve_elements:
        tasks.append("按原顺序和数量原样保留：" + "、".join(request.preserve_elements))
    if tasks:
        tasks.append(f"将【待翻译文本】翻译为 {target}。只输出译文。")
        blocks.extend(["【待翻译文本】\n" + source, "【翻译任务】\n" +
                       "\n".join(f"{i}、{t}" for i, t in enumerate(tasks, 1))])
    elif lines:
        blocks.extend([f"请结合背景信息将以下文本翻译为 {target}。", "【待翻译文本】\n" + source])
    else:
        blocks.append(f"将以下文本翻译为 {target}，注意只需要输出翻译后的结果，不要额外解释：\n\n{source}")
    if request.glossary and not lines and not tasks:
        return "\n".join(blocks)
    return "\n\n".join(blocks)
