# -*- coding: utf-8 -*-
"""Registry of translation engines."""
from .base import (  # noqa: F401
    FATAL_ERRORS,
    AuthError,
    Engine,
    EngineError,
    QuotaError,
    RateLimitError,
    Translation,
    UnreachableError,
    UnsupportedLanguageError,
)
from .base import ConfigError, Context  # noqa: F401
from . import catalog  # noqa: F401

# 0.40.5~beta2 (user request: memory and speed): each engine module is imported the first time it is used, not
# when the add-on starts (most people use two or three of them).
_CLASSES = {
    "google": ("google_web", "GoogleWebEngine"),
    "deepl": ("deepl", "DeepLEngine"),
    "gemini": ("gemini", "GeminiEngine"),
    "openai": ("openai_compat", "OpenAICompatEngine"),
    "mymemory": ("mymemory", "MyMemoryEngine"),
    "libretranslate": ("libretranslate", "LibreTranslateEngine"),
    "azure": ("azure", "AzureEngine"),
    "claude": ("claude", "ClaudeEngine"),
    "mozhi": ("mozhi", "MozhiEngine"),
}
# Every service of the catalog is an engine id; OpenAI-compatible ones share one class.
for _service in catalog.SERVICES:
    if _service.kind == "openai":
        _CLASSES.setdefault(_service.id, _CLASSES["openai"])
ENGINES = _CLASSES  # the engine ids (their classes: ``engine_class``)


def engine_class(engine_id):
    import importlib

    module, name = _CLASSES[engine_id]
    return getattr(importlib.import_module("." + module, __name__), name)


def __getattr__(name):  # engines.PRESETS, engines.OpenAICompatEngine...: imported when asked
    if name == "PRESETS":
        from .openai_compat import PRESETS
        return PRESETS
    for module, class_name in _CLASSES.values():
        if class_name == name:
            return engine_class(next(k for k, v in _CLASSES.items() if v == (module, class_name)))
    raise AttributeError(name)


def create(engine_id, config=None, http=None):
    if engine_id not in _CLASSES:
        raise ValueError("Unknown engine %r (available: %s)" % (engine_id, ", ".join(sorted(_CLASSES))))
    cls = engine_class(engine_id)
    config = dict(config or {})
    if _CLASSES[engine_id] == _CLASSES["openai"] and (engine_id != "openai" or not config.get("preset")):
        config["preset"] = engine_id  # create("groq", ...) = the Groq preset ("openai" + preset: before 0.24.0)
    return cls(config, http=http)
