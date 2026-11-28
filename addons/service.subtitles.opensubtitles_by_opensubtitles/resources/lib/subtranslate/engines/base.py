# -*- coding: utf-8 -*-
"""Translation engine interface and errors."""


class EngineError(Exception):
    """Generic, possibly temporary, engine failure."""

    code = "engine_error"


class AuthError(EngineError):
    """Missing or invalid API key: the engine cannot be used."""

    code = "auth_error"


class QuotaError(EngineError):
    """Free quota exhausted: the engine cannot be used for now."""

    code = "quota_error"


class RateLimitError(EngineError):
    """Too many requests: retry later."""

    code = "rate_limit"

    def __init__(self, message="", retry_after=None):
        EngineError.__init__(self, message)
        self.retry_after = retry_after


class UnsupportedLanguageError(EngineError):
    code = "unsupported_language"


class ConfigError(EngineError):
    """Wrong configuration other than the key (unknown model, bad URL...)."""

    code = "config_error"


class UnreachableError(EngineError):
    """A server of the local network does not answer (address, listening on the network, firewall)."""

    code = "local_unreachable"


# Errors after which an engine is not retried for the current file.
FATAL_ERRORS = (AuthError, QuotaError, UnsupportedLanguageError, ConfigError, UnreachableError)


class Translation(object):
    def __init__(self, texts, detected_source=None):
        self.texts = texts
        self.detected_source = detected_source


class Context(object):
    """Optional information helping context-aware engines (LLMs, DeepL).

    ``before`` / ``after``: neighbouring source lines (not to be translated);
    ``media``: dict with title, show, season, episode, year, plot;
    ``formality``: "default", "more" or "less".
    """

    def __init__(self, before=None, after=None, media=None, formality="default", detected=None):
        self.detected = detected  # source language guessed for the whole file, if any
        self.before = list(before or [])
        self.after = list(after or [])
        self.media = dict(media or {})
        self.formality = formality or "default"


class Engine(object):
    """Base class of translation engines.

    Subclasses implement ``_translate`` for one batch. Batches never exceed
    ``max_chars`` characters nor ``max_items`` texts.
    """

    id = "base"
    name = "Base"
    requires_key = False
    max_chars = 4000
    max_items = 100
    max_retries = 3  # retries on rate limits / network errors
    context_lines = 0  # neighbouring lines sent as context (0 = none)
    min_interval = 0.0  # seconds to wait between two requests (0 = none)

    @property
    def cache_id(self):
        """Identifies the engine and its settings that change the output."""
        return self.id

    def __init__(self, config=None, http=None):
        from ..http import HttpClient

        self.config = config or {}
        self.http = http or HttpClient()

    def target_code(self, target):
        """Engine-specific code for a SubTranslate language code, or raise."""
        raise NotImplementedError

    def source_code(self, source):
        return self.target_code(source)

    def translate(self, texts, target, source=None, context=None):
        """Translate a batch; returns a Translation with as many texts."""
        if not texts:
            return Translation([])
        result = self._translate(list(texts), self.target_code(target),
                                 self.source_code(source) if source else None,
                                 context or Context())
        if len(result.texts) != len(texts):
            raise EngineError("%s returned %d texts instead of %d" % (self.name, len(result.texts), len(texts)))
        return result

    def _translate(self, texts, target, source, context):
        raise NotImplementedError

    def test(self, target="fr"):
        """Check the configuration with a short translation; returns it, or raises."""
        return self.translate(["Hello, how are you?"], target, "en").texts[0]
