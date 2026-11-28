# -*- coding: utf-8 -*-
"""DeepL API (Free or Pro) with the user's own key.

Free keys end with ``:fx`` and use api-free.deepl.com.
"""
from .. import languages
from .base import (
    AuthError,
    Engine,
    EngineError,
    QuotaError,
    RateLimitError,
    Translation,
    UnsupportedLanguageError,
)

FREE_URL = "https://api-free.deepl.com"
PRO_URL = "https://api.deepl.com"

FORMALITY = {"default": None, "more": "prefer_more", "less": "prefer_less"}


class DeepLEngine(Engine):
    id = "deepl"
    name = "DeepL"
    requires_key = True
    max_chars = 20000
    max_items = 50  # DeepL limit per request

    @property
    def api_key(self):
        return (self.config.get("api_key") or "").strip()

    @property
    def base_url(self):
        return FREE_URL if self.api_key.endswith(":fx") else PRO_URL

    def _headers(self):
        if not self.api_key:
            raise AuthError("DeepL: no API key configured")
        return {"Authorization": "DeepL-Auth-Key %s" % self.api_key}

    def target_code(self, target):
        lang = languages.get(target)
        if lang is not None and lang.deepl:
            return lang.deepl
        if lang is not None:
            # Not in DeepL's historical list: try the plain code, DeepL answers
            # with an explicit error if it does not support it.
            return lang.code.split("-")[0].upper()
        raise UnsupportedLanguageError("DeepL: unsupported language %r" % target)

    def source_code(self, source):
        # Source languages have no regional variant at DeepL.
        return self.target_code(source).split("-")[0]

    def _check(self, resp):
        if resp.status in (401, 403):
            raise AuthError("DeepL: invalid API key")
        if resp.status == 456:
            raise QuotaError("DeepL: monthly quota exceeded")
        if resp.status == 429:
            raise RateLimitError("DeepL: too many requests")
        if resp.status == 400:
            message = resp.text
            if "lang" in message.lower():
                raise UnsupportedLanguageError("DeepL: %s" % message[:200])
            raise EngineError("DeepL: bad request %s" % message[:200])
        if resp.status >= 500:
            raise RateLimitError("DeepL: server unavailable (HTTP %d)" % resp.status)
        if resp.status != 200:
            raise EngineError("DeepL: HTTP %d" % resp.status)

    context_lines = 5

    def _translate(self, texts, target, source, context):
        body = {"text": texts, "target_lang": target, "preserve_formatting": True}
        if source:
            body["source_lang"] = source
        level = context.formality if context.formality != "default" else self.config.get("formality")
        formality = FORMALITY.get(level or "default")
        if formality:
            body["formality"] = formality
        if context.before:
            # Not translated nor billed; helps with pronouns and register.
            body["context"] = " ".join(context.before)
        resp = self.http.post(self.base_url + "/v2/translate", json_body=body, headers=self._headers())
        self._check(resp)
        try:
            items = resp.json()["translations"]
            out = [item["text"] for item in items]
            detected = items[0].get("detected_source_language") if items else None
        except (ValueError, KeyError, TypeError):
            raise EngineError("DeepL: unexpected answer")
        return Translation(out, languages.normalize(detected) if detected else None)

    def usage(self):
        """Return ``(used, limit)`` characters for the current period."""
        resp = self.http.get(self.base_url + "/v2/usage", headers=self._headers())
        self._check(resp)
        data = resp.json()
        return int(data.get("character_count", 0)), int(data.get("character_limit", 0))

    def test(self, target="fr"):
        """Checks the key; returns ``(used, limit)`` characters of the current period."""
        return self.usage()
