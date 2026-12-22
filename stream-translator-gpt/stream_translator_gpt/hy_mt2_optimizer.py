"""Bounded, opt-in prompt construction and unified optimizer configuration."""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, Mapping


OPTIMIZER_FAMILY_CONFIGS: dict[str, dict[str, Any]] = {
    "hy_mt2": {
        "prefix": "hy_mt2",
        "strict_aliases": False,
    },
    "index_translate": {
        "prefix": "index_translate",
        "strict_aliases": True,
    },
}


def clamp_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    raw = default if value is None else value
    return max(minimum, min(maximum, int(raw)))


@dataclass(frozen=True)
class OptimizerSettings:
    context_window: int = 3
    max_context_chars: int = 1000
    max_terms: int = 10
    style: bool = True
    style_text: str = ""
    preferences: str = ""


@dataclass(frozen=True)
class ResolvedOptimizerConfig:
    model_family: str
    enabled: bool = False
    settings: OptimizerSettings | None = None
    debug: bool = False
    glossary_folder: str | None = None
    aliases_raw: str | None = None
    strict_aliases: bool = False
    aliases_key: str = "aliases"

    def merge_glossary(self, base_glossary: Mapping[str, str] | None) -> dict[str, str]:
        merged = dict(base_glossary or {})
        if not self.enabled:
            return merged
        return merge_optimizer_glossary(
            merged,
            glossary_folder=self.glossary_folder,
            aliases_raw=self.aliases_raw,
            strict_aliases=self.strict_aliases,
            aliases_key=self.aliases_key,
        )


def merge_optimizer_glossary(
    base_glossary: Mapping[str, str] | None,
    *,
    glossary_folder: str | None = None,
    aliases_raw: str | None = None,
    strict_aliases: bool = False,
    aliases_key: str = "aliases",
) -> dict[str, str]:
    merged = dict(base_glossary or {})
    if glossary_folder:
        from .hy_mt2_glossary import load_glossary_folder
        for source, target in load_glossary_folder(glossary_folder).items():
            merged.setdefault(source, target)
    if aliases_raw:
        if strict_aliases:
            aliases = json.loads(aliases_raw)
            if not isinstance(aliases, dict):
                raise ValueError(f"{aliases_key} must be a JSON object")
            for alias, target in aliases.items():
                if isinstance(alias, str) and isinstance(target, str) and alias and target:
                    merged.setdefault(alias, target)
        else:
            try:
                aliases = json.loads(aliases_raw)
                if isinstance(aliases, dict):
                    for alias, target in aliases.items():
                        if isinstance(alias, str) and isinstance(target, str) and alias and target:
                            merged.setdefault(alias, target)
            except (TypeError, ValueError):
                pass
    return merged


def resolve_optimizer_settings(
    options: Mapping[str, Any],
    model_family: str,
) -> ResolvedOptimizerConfig:
    """Resolve and clamp optimizer settings for the given model family."""
    family_spec = OPTIMIZER_FAMILY_CONFIGS.get(model_family)
    if family_spec is None:
        return ResolvedOptimizerConfig(model_family=model_family, enabled=False)

    prefix = family_spec["prefix"]
    strict_aliases = bool(family_spec["strict_aliases"])
    aliases_key = f"{prefix}_aliases"
    glossary_folder = options.get(f"{prefix}_glossary_folder")
    aliases_raw = options.get(aliases_key)
    enabled = bool(options.get(f"{prefix}_optimizer_enabled", False))
    if not enabled:
        return ResolvedOptimizerConfig(
            model_family=model_family,
            enabled=False,
            settings=None,
            debug=False,
            glossary_folder=glossary_folder,
            aliases_raw=aliases_raw,
            strict_aliases=strict_aliases,
            aliases_key=aliases_key,
        )

    raw_style = options.get(f"{prefix}_style", True)
    settings = OptimizerSettings(
        context_window=clamp_int(options.get(f"{prefix}_context_window", 3), 3, 0, 5),
        max_context_chars=clamp_int(options.get(f"{prefix}_max_context_chars", 1000), 1000, 0, 4000),
        max_terms=clamp_int(options.get(f"{prefix}_max_terms", 10), 10, 0, 30),
        style=True if raw_style is None else bool(raw_style),
        style_text=str(options.get(f"{prefix}_style_text", "") or ""),
        preferences=str(options.get(f"{prefix}_preferences", "") or ""),
    )
    return ResolvedOptimizerConfig(
        model_family=model_family,
        enabled=True,
        settings=settings,
        debug=bool(options.get(f"{prefix}_debug", False)),
        glossary_folder=glossary_folder,
        aliases_raw=aliases_raw,
        strict_aliases=strict_aliases,
        aliases_key=aliases_key,
    )


def optimizer_client_kwargs(options: Mapping[str, Any], model_family: str) -> dict[str, Any]:
    """Build LLMClient optimizer keyword arguments from pipeline options."""
    kwargs: dict[str, Any] = {}
    for family, spec in OPTIMIZER_FAMILY_CONFIGS.items():
        prefix = spec["prefix"]
        enabled_key = f"{prefix}_optimizer_enabled"
        enabled = bool(options.get(enabled_key))
        if family == "hy_mt2":
            enabled = enabled and model_family == "hy_mt2"
        kwargs.update({
            enabled_key: enabled,
            f"{prefix}_context_window": options.get(f"{prefix}_context_window", 3),
            f"{prefix}_max_context_chars": options.get(f"{prefix}_max_context_chars", 1000),
            f"{prefix}_max_terms": options.get(f"{prefix}_max_terms", 10),
            f"{prefix}_style": options.get(f"{prefix}_style", True),
            f"{prefix}_style_text": options.get(f"{prefix}_style_text", ""),
            f"{prefix}_preferences": options.get(f"{prefix}_preferences", ""),
            f"{prefix}_debug": options.get(f"{prefix}_debug", False),
            f"{prefix}_aliases": options.get(f"{prefix}_aliases"),
            f"{prefix}_glossary_folder": options.get(f"{prefix}_glossary_folder"),
        })
    return kwargs


def build_prompt(source: str, prompt: str, glossary: dict[str, str],
                 previous_sources: tuple[str, ...], settings: OptimizerSettings) -> str:
    blocks = []
    if settings.style and settings.style_text.strip():
        blocks.append("〖翻譯要求〗\n" + settings.style_text.strip()[:500])
    if settings.preferences.strip():
        blocks.append("〖個人翻譯偏好〗\n" + settings.preferences.strip()[:500])
    source_lower = source.lower()
    matches = [(key, value) for key, value in glossary.items()
               if key and key.lower() in source_lower and value]
    matches.sort(key=lambda pair: (-len(pair[0]), pair[0]))
    if matches:
        terms = "\n".join(f"{key} 翻譯成 {value}"
                          for key, value in matches[:max(0, settings.max_terms)])
        if terms:
            blocks.append(f"〖術語〗\n{terms}")
    context = list(previous_sources[-max(0, settings.context_window):]) if settings.context_window else []
    if context:
        # Keep the newest complete utterances within the character budget.
        selected = []
        remaining = max(0, settings.max_context_chars)
        for line in reversed(context):
            line = line.strip()
            if line and len(line) <= remaining:
                selected.append(line)
                remaining -= len(line)
        if selected:
            blocks.append("〖背景資訊，僅供理解，不要翻譯或重複〗\n" + "\n".join(reversed(selected)))
    blocks.append(f"{prompt}：\n{source}")
    return "\n\n".join(blocks)
