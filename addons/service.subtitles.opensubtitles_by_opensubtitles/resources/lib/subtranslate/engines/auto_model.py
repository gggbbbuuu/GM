# -*- coding: utf-8 -*-
"""Automatic choice of an AI model from the list a service gives (0.31.0, user decision).

The model saved in the settings (the default one, or one the user chose) is kept as long as it works.
When the service says it no longer exists (retired, renamed, not offered to this account), the best
model of its current list is chosen, the request is sent again, and the setting becomes "auto": from
then on the choice is made from the list each time, until the user chooses a model again.

Choice: the families of the service, in order of preference (e.g. Groq: "llama-*-versatile", then
"llama-*-instant"...); in a family, the fast range first ("flash", "lite", "mini", "small"...), then
the standard one, the very small ones ("nano", 1-3B), then the large ones ("pro", "max", "opus"...);
then a "latest" alias, then the most recent (creation date when the service gives one, else the
version numbers of the name: 4.1 > 3.3, 2506 > 2503). Claude: Sonnet, then Haiku, then Opus.
"""
import re

from .base import ConfigError

AUTO = "auto"


class ModelGoneError(ConfigError):
    """The service says the model does not exist (any more) or is not offered to this account."""


# Never chosen automatically: cannot translate, think for long, or are not stable. allam (0.37.0~beta16): a
# small Arabic / English model that answered in English and outside the format asked (user report, Groq).
_EXCLUDE = re.compile(
    r"guard|whisper|\btts\b|-tts|tts-|embed|rerank|moderation|orpheus|playai|\bocr\b|-ocr|parse|retriever|"
    r"allam|reward|safety|thinking|reasoner|reasoning|\br1\b|-r1|magistral|qwq|\bo1\b|\bo3\b|\bo4\b|"
    r"preview|\bexp\b|-exp|experimental|image|vision-only|audio|realtime|transcribe|search|"
    r"codex|coder|codestral|devstral|-code\b|code-|pixtral|voxtral|computer-use|instruct-vl-only", re.I)
_UNSTABLE = re.compile(r"preview|\bexp\b|-exp|experimental", re.I)
_FAST = re.compile(r"flash|lite|mini|small|instant|turbo|haiku|\bair\b|-air", re.I)
_SMALL = re.compile(r"nano|(?<![\d.])[1-3](\.\d)?b\b", re.I)
_LARGE = re.compile(r"\bpro\b|-pro|\bmax\b|-max|ultra|large|opus|405b", re.I)

# Families of each service, best first (regular expressions, searched in the model id).
FAMILIES = {
    "claude": [r"sonnet", r"haiku", r"opus"],
    "gemini": [r"^gemini-flash-lite-latest$", r"flash-lite", r"^gemini-flash-latest$", r"flash", r"gemini"],
    "openai": [r"^gpt-[\d.o]+-mini", r"^gpt-"],
    "groq": [r"llama-[\d.]+-\d+b-versatile", r"llama.*instant", r"gpt-oss", r"llama", r"qwen|kimi|mistral|gemma"],
    "mistral": [r"mistral-small", r"mistral-medium", r"ministral|open-mistral|mistral-large|mistral"],
    "deepseek": [r"^deepseek-chat$", r"deepseek-v", r"deepseek"],
    "xai": [r"grok.*mini", r"grok"],
    "together": [r"llama.*instruct.*turbo", r"llama.*instruct", r"qwen.*instruct", r"instruct"],
    "cerebras": [r"llama", r"qwen", r"gpt-oss"],
    "siliconflow": [r"deepseek-v[\d.]+-flash", r"deepseek-v", r"qwen", r"glm"],
    "qwen": [r"^qwen-(flash|turbo|plus|max)", r"qwen"],
    "kimi": [r"^kimi-latest$", r"kimi|moonshot"],
    "glm": [r"glm-[\d.]+-flash", r"glm"],
    "nvidia": [r"nemotron-[\d.]+-super", r"nemotron", r"llama|mistral|qwen|gemma"],
    "cloudflare": [r"mistral-small", r"llama-3\.3-70b|llama-4", r"llama", r"gemma|qwen|mistral"],
    "ovh": [r"mistral-small", r"llama", r"qwen|mistral|gemma"],
    "openrouter": [r"gemma.*:free$", r"llama.*:free$", r":free$", r"^openrouter/free$"],
}


def version_key(name):
    """Numbers of a model id, to compare versions: (4, 1, 70) > (3, 3, 70)."""
    return tuple(int(n) for n in re.findall(r"\d+", name))


def _range(name):
    if _LARGE.search(name):
        return 3
    if _SMALL.search(name):
        return 2
    return 0 if _FAST.search(name) else 1


def pick(service_id, names, created=None, exclude=()):
    """The model to use among ``names`` (the service's list), or None. ``created``: {id: timestamp}."""
    created = created or {}
    left = [n for n in names if n and n not in exclude]
    usable = [n for n in left if not _EXCLUDE.search(n)]
    if not usable:  # only previews or experimental ones: better than nothing
        usable = [n for n in left if _UNSTABLE.search(n) and not _EXCLUDE.search(_UNSTABLE.sub("", n))]
    for family in FAMILIES.get(service_id, []) + [r"."]:
        group = [n for n in usable if re.search(family, n, re.I)]
        if group:
            return min(group, key=lambda n: (_range(n), "latest" not in n.lower(),
                                             -(created.get(n) or 0), _negated(version_key(n)), n))
    return None


def _negated(key):
    return tuple(-n for n in key)
