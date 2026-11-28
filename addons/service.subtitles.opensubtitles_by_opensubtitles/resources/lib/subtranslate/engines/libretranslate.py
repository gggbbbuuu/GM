# -*- coding: utf-8 -*-
"""LibreTranslate: open-source translation server (self-hosted, or an instance
with an API key). Free and unlimited when hosted on your own computer/NAS."""
from .. import languages
from .base import (
    AuthError,
    ConfigError,
    Engine,
    EngineError,
    RateLimitError,
    Translation,
    UnsupportedLanguageError,
)

_CODES = {"zh-CN": "zh", "zh-TW": "zt", "pt-BR": "pb", "pt-PT": "pt", "nb": "nb"}


class LibreTranslateEngine(Engine):
    id = "libretranslate"
    name = "LibreTranslate"
    max_chars = 3000
    max_items = 40

    @property
    def base_url(self):
        return (self.config.get("url") or "").strip().rstrip("/")

    @property
    def cache_id(self):
        return "libretranslate:%s" % self.base_url

    def target_code(self, target):
        lang = languages.get(target)
        if lang is None:
            raise UnsupportedLanguageError("LibreTranslate: unsupported language %r" % target)
        return _CODES.get(lang.code, lang.code.split("-")[0])

    def _translate(self, texts, target, source, context):
        if not self.base_url:
            raise ConfigError("LibreTranslate: no server URL configured")
        body = {"q": texts, "source": source or "auto", "target": target, "format": "text"}
        key = (self.config.get("api_key") or "").strip()
        if key:
            body["api_key"] = key
        resp = self.http.post(self.base_url + "/translate", json_body=body)
        if resp.status in (401, 403):
            raise AuthError("LibreTranslate: API key missing or invalid")
        if resp.status == 429:
            raise RateLimitError("LibreTranslate: too many requests")
        if resp.status == 404:
            raise ConfigError("LibreTranslate: wrong server URL")
        if resp.status == 400:
            message = resp.text[:200]
            if "language" in message.lower():
                raise UnsupportedLanguageError("LibreTranslate: %s" % message)
            raise EngineError("LibreTranslate: %s" % message)
        if resp.status >= 500:
            raise RateLimitError("LibreTranslate: server error (HTTP %d)" % resp.status)
        if resp.status != 200:
            raise EngineError("LibreTranslate: HTTP %d" % resp.status)
        try:
            data = resp.json()
            out = data["translatedText"]
        except (ValueError, KeyError, TypeError):
            raise EngineError("LibreTranslate: unexpected answer")
        if isinstance(out, str):
            out = [out]
        detected = data.get("detectedLanguage")
        if isinstance(detected, list):
            detected = detected[0] if detected else None
        code = detected.get("language") if isinstance(detected, dict) else None
        return Translation([str(t) for t in out], languages.normalize(code) if code else None)
