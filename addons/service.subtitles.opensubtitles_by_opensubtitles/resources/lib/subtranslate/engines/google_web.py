# -*- coding: utf-8 -*-
"""Google Translate through its public web endpoint (no API key).

Unofficial: free and without configuration, but Google may throttle or
change it at any time. Texts of a batch are sent joined by newlines and the
answer is split back on newlines; if the count does not match, the batch is
split in two and retried.
"""
from .. import languages
from .base import (
    Engine,
    EngineError,
    RateLimitError,
    Translation,
    UnsupportedLanguageError,
)

class GoogleBlockedError(RateLimitError):
    """Google is limiting requests from this connection (HTTP 429/503)."""

    code = "google_blocked"


URL = "https://translate.googleapis.com/translate_a/single"


class GoogleWebEngine(Engine):
    id = "google"
    name = "Google Translate"
    requires_key = False
    max_chars = 4000
    max_items = 120
    # Unofficial endpoint: space the requests out so that a whole subtitle does not look like a burst.
    min_interval = 1.0

    def target_code(self, target):
        lang = languages.get(target)
        if lang is not None and lang.google:
            return lang.google
        if target and len(target) <= 5:
            return target  # Let Google decide for languages outside our list.
        raise UnsupportedLanguageError("Google: unsupported language %r" % target)

    def _request(self, texts, target, source):
        resp = self.http.post(
            URL,
            params={"client": "gtx", "sl": source or "auto", "tl": target, "dt": "t", "ie": "UTF-8", "oe": "UTF-8"},
            form={"q": "\n".join(texts)},
        )
        if resp.status == 429 or resp.status == 503:
            raise GoogleBlockedError("Google: too many requests (HTTP %d)" % resp.status,
                                     retry_after=_retry_after(resp))
        if resp.status == 400 and "language" in resp.text.lower():
            raise UnsupportedLanguageError("Google: unsupported language %r" % target)
        if resp.status != 200:
            raise EngineError("Google: HTTP %d" % resp.status)
        try:
            data = resp.json()
            joined = "".join(part[0] for part in data[0] if part and part[0])
            detected = data[2] if len(data) > 2 and isinstance(data[2], str) else None
        except (ValueError, TypeError, IndexError):
            raise EngineError("Google: unexpected answer")
        lines = [line.strip() for line in joined.split("\n")]
        while len(lines) > len(texts) and lines and not lines[-1]:
            lines.pop()
        return lines, detected

    def _translate(self, texts, target, source, context=None):
        lines, detected = self._request(texts, target, source)
        if len(lines) == len(texts):
            return Translation(lines, languages.normalize(detected) if detected else None)
        if len(texts) == 1:
            return Translation([" ".join(l for l in lines if l)], languages.normalize(detected) if detected else None)
        middle = len(texts) // 2
        first = self._translate(texts[:middle], target, source, context)
        second = self._translate(texts[middle:], target, source, context)
        return Translation(first.texts + second.texts, first.detected_source or second.detected_source)


def _retry_after(resp):
    value = resp.header("Retry-After")
    try:
        return float(value) if value else None
    except ValueError:
        return None
