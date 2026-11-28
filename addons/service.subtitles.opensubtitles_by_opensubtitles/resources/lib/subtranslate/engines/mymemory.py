# -*- coding: utf-8 -*-
"""MyMemory (translated.net): free, no key.

Free quota: about 5,000 characters/day anonymously, 50,000/day when an e-mail
address is given (setting). Requests are limited to 500 bytes, so lines are
sent in small groups joined by newlines.
"""
from .. import languages
from .base import Engine, EngineError, QuotaError, RateLimitError, Translation, UnsupportedLanguageError

URL = "https://api.mymemory.translated.net/get"
MAX_BYTES = 480


class MyMemoryEngine(Engine):
    id = "mymemory"
    name = "MyMemory"
    max_chars = 230  # characters; checked again in bytes below
    max_items = 12

    def target_code(self, target):
        lang = languages.get(target)
        if lang is None:
            raise UnsupportedLanguageError("MyMemory: unsupported language %r" % target)
        return lang.code if "-" in lang.code else lang.code.split("-")[0]

    def _request(self, text, target, source):
        params = {"q": text, "langpair": "%s|%s" % (source or "autodetect", target)}
        email = (self.config.get("email") or "").strip()
        if email:
            params["de"] = email
        resp = self.http.get(URL, params=params)
        if resp.status == 429:
            raise QuotaError("MyMemory: daily free quota exhausted")
        if resp.status >= 500:
            raise RateLimitError("MyMemory: service unavailable (HTTP %d)" % resp.status)
        try:
            data = resp.json()
        except ValueError:
            raise EngineError("MyMemory: HTTP %d" % resp.status)
        status = int(data.get("responseStatus") or resp.status)
        translated = (data.get("responseData") or {}).get("translatedText") or ""
        details = str(data.get("responseDetails") or "")
        if status == 429 or "YOU USED ALL AVAILABLE FREE TRANSLATIONS" in translated.upper():
            raise QuotaError("MyMemory: daily free quota exhausted")
        if status == 403 and "LANGUAGE" in details.upper():
            raise UnsupportedLanguageError("MyMemory: %s" % details[:150])
        if status != 200:
            raise EngineError("MyMemory: %s" % (details[:150] or status))
        return translated

    def _translate(self, texts, target, source, context):
        source = source or (self.source_code(context.detected) if getattr(context, "detected", None) else None)
        joined = "\n".join(texts)
        if len(joined.encode("utf-8")) > MAX_BYTES and len(texts) > 1:
            middle = len(texts) // 2
            first = self._translate(texts[:middle], target, source, context)
            second = self._translate(texts[middle:], target, source, context)
            return Translation(first.texts + second.texts)
        lines = [line.strip() for line in self._request(joined, target, source).split("\n")]
        if len(lines) == len(texts):
            return Translation(lines)
        if len(texts) == 1:
            return Translation([" ".join(lines)])
        middle = len(texts) // 2
        first = self._translate(texts[:middle], target, source, context)
        second = self._translate(texts[middle:], target, source, context)
        return Translation(first.texts + second.texts)

