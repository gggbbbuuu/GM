# -*- coding: utf-8 -*-
"""Mozhi: open-source translation front-end, here with its Google engine (no key).

Public instances are run by volunteers: when one does not answer properly, the next
one is tried, and the last one that worked is used first next time. Instances were
chosen in November 2026 from the LibRedirect list, after testing them (3 rounds,
30-line texts).
"""
from .. import languages
from ..http import NetworkError
from .base import Engine, EngineError, RateLimitError, Translation, UnsupportedLanguageError

INSTANCES = [
    "https://mozhi.adminforge.de",
    "https://mozhi.ducks.party",
    "https://mzh.dc09.xyz",
    "https://mozhi.pussthecat.org",
]

_preferred = [0]  # index of the last instance that worked (shared by all engines of the process)


class MozhiEngine(Engine):
    id = "mozhi"
    name = "Mozhi"
    requires_key = False
    max_chars = 3000
    max_items = 80
    min_interval = 0.5

    def target_code(self, target):
        lang = languages.get(target)
        if lang is not None and lang.google:
            return lang.google
        raise UnsupportedLanguageError("Mozhi: unsupported language %r" % target)

    def _post(self, instance, texts, target, source):
        resp = self.http.post(instance + "/api/translate", form={
            "engine": "google", "from": source or "auto", "to": target, "text": "\n".join(texts)})
        if resp.status != 200:
            raise EngineError("HTTP %d" % resp.status)
        try:
            data = resp.json()
            text = data["translated-text"]
        except (ValueError, KeyError, TypeError):
            raise EngineError("unexpected answer")  # e.g. an anti-bot page
        if not text and any(t.strip() for t in texts):
            raise EngineError("empty answer")
        return text, data.get("detected") or None

    def _request(self, texts, target, source):
        count = len(INSTANCES)
        errors = []
        for step in range(count):
            index = (_preferred[0] + step) % count
            try:
                result = self._post(INSTANCES[index], texts, target, source)
            except (EngineError, NetworkError) as err:
                errors.append("%s: %s" % (INSTANCES[index].split("//")[-1], err))
                continue
            _preferred[0] = index
            return result
        raise RateLimitError("Mozhi: no instance available (%s)" % "; ".join(errors))

    def _translate(self, texts, target, source, context=None):
        joined, detected = self._request(texts, target, source)
        lines = [line.strip() for line in joined.split("\n")]
        while len(lines) > len(texts) and lines and not lines[-1]:
            lines.pop()
        detected = languages.normalize(detected) if detected and detected != "auto" else None
        if len(lines) == len(texts):
            return Translation(lines, detected)
        if len(texts) == 1:
            return Translation([" ".join(l for l in lines if l)], detected)
        middle = len(texts) // 2
        first = self._translate(texts[:middle], target, source, context)
        second = self._translate(texts[middle:], target, source, context)
        return Translation(first.texts + second.texts, first.detected_source or second.detected_source)
