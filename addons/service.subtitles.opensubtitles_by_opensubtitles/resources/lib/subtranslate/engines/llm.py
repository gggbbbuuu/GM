# -*- coding: utf-8 -*-
"""Common logic of LLM-based engines (prompt, JSON answer, validation).

Lines are sent as a JSON object ``{"1": "...", "2": "..."}`` and the model
must answer with the same ids. The answer is validated; when it is not
usable (invalid JSON, missing ids, truncated), the batch is retried once and
then split in two, down to single lines.
"""
import json
import re

from .. import languages
from . import auto_model
from .base import Engine, EngineError, Translation

SYSTEM_PROMPT = """You are a professional subtitle translator for films and TV series.
Translate the subtitle lines from {source} into {target}.

Rules:
- Answer ONLY with a JSON object mapping each line id to its translation, e.g. {{"1": "...", "2": "..."}}, with exactly the same ids as in "lines".
- One translation per id: never merge, split, skip or reorder lines. When a sentence continues over several ids, keep each part in its own id.
- Write natural, idiomatic, spoken {target}, as concise as possible: subtitles are read quickly.
- Keep the way characters address each other consistent from one line to the next{formality}.
- Keep proper names. Keep symbols such as ♪. Translate sound descriptions such as [door slams].
- "previous_lines", "next_lines" and "work" are context only: do not translate them.
- No notes, explanations, quotes or markdown."""

FORMALITY_HINTS = {
    "more": " and prefer the formal address (for example \"vous\" in French, \"Sie\" in German)",
    "less": " and prefer the informal address (for example \"tu\" in French, \"du\" in German)",
}

_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.I)
_THINK_RE = re.compile(r"<think>.*?</think>", re.S | re.I)


class InvalidOutput(EngineError):
    """The model answer cannot be mapped to the requested lines."""


def language_label(code):
    lang = languages.get(code) if code else None
    if lang is None:
        return code or "the original language"
    return lang.name_en


def describe_media(media):
    """Short description such as ``Show S01E02 "Pilot" (2024)``."""
    if not media:
        return ""
    if media.get("show"):
        text = media["show"]
        try:
            text += " S%02dE%02d" % (int(media["season"]), int(media["episode"]))
        except (KeyError, TypeError, ValueError):
            pass
        if media.get("title"):
            text += ' "%s"' % media["title"]
    else:
        text = media.get("title") or ""
    if text and media.get("year"):
        text += " (%s)" % media["year"]
    return text.strip()


def build_messages(texts, target, source, context):
    system = SYSTEM_PROMPT.format(
        source=language_label(source) if source else "the original language (detect it)",
        target=language_label(target),
        formality=FORMALITY_HINTS.get(context.formality, ""),
    )
    payload = {}
    work = describe_media(context.media)
    if work:
        payload["work"] = work
        if context.media.get("plot"):
            payload["synopsis"] = context.media["plot"][:600]
    if context.before:
        payload["previous_lines"] = context.before
    payload["lines"] = {str(i): text for i, text in enumerate(texts, 1)}
    if context.after:
        payload["next_lines"] = context.after
    return system, json.dumps(payload, ensure_ascii=False)


def parse_answer(content, count):
    """Return the list of ``count`` translations found in a model answer."""
    if not content:
        raise InvalidOutput("empty answer")
    text = _THINK_RE.sub("", content).strip()
    text = _FENCE_RE.sub("", text).strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise InvalidOutput("no JSON object in answer")
    try:
        data = json.loads(text[start:end + 1])
    except ValueError:
        raise InvalidOutput("invalid JSON")
    if isinstance(data, dict) and isinstance(data.get("lines"), (dict, list)):
        data = data["lines"]
    if isinstance(data, list):
        data = {str(i): v for i, v in enumerate(data, 1)}
    if not isinstance(data, dict):
        raise InvalidOutput("unexpected JSON")
    out = []
    for i in range(1, count + 1):
        value = data.get(str(i))
        if value is None:
            raise InvalidOutput("line %d missing" % i)
        if isinstance(value, list):
            value = " ".join(str(v) for v in value)
        out.append(" ".join(str(value).split()))
    return out


class LLMEngine(Engine):
    """Base class: subclasses implement ``complete(system, user) -> str``."""

    requires_key = True
    max_items = 80
    max_chars = 8000
    max_retries = 6  # free tiers have low per-minute limits
    context_lines = 4
    timeout = 120
    default_model = ""

    def __init__(self, config=None, http=None):
        if http is None:
            from ..http import HttpClient

            http = HttpClient(timeout=int((config or {}).get("timeout") or self.timeout))
        Engine.__init__(self, config, http)
        batch = int(self.config.get("batch_size") or 0)
        if batch > 0:
            self.max_items = batch
            self.max_chars = batch * 100

    on_model_change = None  # (engine, old, new): set by Kodi to save "auto" and tell the user (0.31.0)
    _forced_model = None  # chosen automatically after the saved model disappeared
    _picked_model = None  # "auto": chosen from the service's list

    @property
    def model(self):
        return self._chosen_model((self.config.get("model") or "").strip() or self.default_model)

    def _chosen_model(self, saved):
        """The model to use: the one chosen after the saved one disappeared, the automatic choice when the
        setting is "auto", else the saved one."""
        if self._forced_model:
            return self._forced_model
        if saved.lower() == auto_model.AUTO:
            return self.auto_model()
        return saved

    def auto_model(self):
        """Best model of the service's current list (once per engine), else the suggested model."""
        if self._picked_model is None:
            self._picked_model = ""
            try:
                self._picked_model = auto_model.pick(self.id, self.models(), getattr(self, "model_dates", None)) or ""
            except Exception:  # key refused, no answer...: the request itself will tell
                pass
        return self._picked_model or self.default_model

    def models(self):
        return []

    def _switch_model(self):
        """The saved model does not exist any more: the best one of the list takes over (0.31.0)."""
        if self._forced_model is not None:
            return False
        old = self.model
        self._forced_model = ""
        try:
            new = auto_model.pick(self.id, self.models(), getattr(self, "model_dates", None), exclude=(old,))
        except Exception:
            new = None
        if not new or new == old:
            return False
        self._forced_model = new
        if self.on_model_change:
            try:
                self.on_model_change(self, old, new)
            except Exception:
                pass
        return True

    @property
    def cache_id(self):
        return "%s:%s" % (self.id, self._cache_model())

    def _cache_model(self):
        """The model in the cache key: "auto" when the setting is "auto" (2026-12-19, Graylog: the same track
        translated again and again; the model found in the service's list, or the default one when the list could
        not be read, changed the key), else the model used."""
        saved = (self.config.get("model") or "").strip() or self.default_model
        if saved.lower() == auto_model.AUTO and not self._forced_model:
            return auto_model.AUTO
        return self.model

    def target_code(self, target):
        return languages.normalize(target) or target

    def complete(self, system, user):
        raise NotImplementedError

    def _translate(self, texts, target, source, context, attempt=0):
        key = (tuple(texts), target, source)
        done = self._parts.get(key) if self._parts is not None else None
        if done is not None:  # 2026-12-07: translated before a "wait" of the service sent the batch again
            return done
        system, user = build_messages(texts, target, source, context)
        try:
            result = Translation(parse_answer(self.complete(system, user), len(texts)))
            self._keep_part(key, result)
            return result
        except auto_model.ModelGoneError:
            if not self._switch_model():
                raise
            return self._translate(texts, target, source, context, attempt)
        except InvalidOutput as err:
            if attempt == 0:
                return self._translate(texts, target, source, context, 1)
            if len(texts) == 1:
                raise EngineError("%s: unusable answer (%s)" % (self.name, err))
        middle = len(texts) // 2
        first = self._translate(texts[:middle], target, source, context)
        second = self._translate(texts[middle:], target, source, context)
        return Translation(first.texts + second.texts)

    # 2026-12-07 (user's log, Groq free: a batch split in parts, then "tokens per minute used up": the pipeline waits
    # and sends the whole batch again, and the parts translated were lost, the batch starting over every minute): the
    # parts translated are kept for a while, a batch sent again takes them back.
    _parts = None
    PARTS_KEPT = 64

    def _keep_part(self, key, result):
        if self._parts is None:
            self._parts = {}
        if len(self._parts) >= self.PARTS_KEPT:
            self._parts.pop(next(iter(self._parts)))
        self._parts[key] = result

    test_timeout = 45  # seconds: "Test connection" must not wait minutes on a busy service
    test_retries = 2

    def test(self, target="fr"):
        """A short translation; retried a few seconds later when the service is busy (429 / 5xx)."""
        import time

        from ..http import HttpClient
        from .base import RateLimitError

        timeout = getattr(self.http, "timeout", None)
        if isinstance(self.http, HttpClient) and timeout and timeout > self.test_timeout:
            self.http.timeout = self.test_timeout
        try:
            for attempt in range(self.test_retries + 1):
                try:
                    result = self.translate(["Hello, how are you?", "I'm fine, thanks."], target, "en")
                    break
                except RateLimitError as err:
                    if attempt == self.test_retries:
                        raise
                    time.sleep(min(err.retry_after or 3 * (attempt + 1), 10))
        finally:
            if isinstance(self.http, HttpClient) and timeout:
                self.http.timeout = timeout
        return "%s / %s  [%s]" % (result.texts[0], result.texts[1], self.model or "?")
