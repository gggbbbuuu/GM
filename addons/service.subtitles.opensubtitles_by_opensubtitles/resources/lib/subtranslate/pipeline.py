# -*- coding: utf-8 -*-
"""Translate a whole subtitle file with a chain of engines."""
import logging
import time

from . import formats, langdetect, languages, sdh, segments, subtitle
from .engines.base import FATAL_ERRORS, Context, EngineError, RateLimitError
from .http import NetworkError

# Bump when a change alters the produced files, to invalidate the cache.
FORMAT_VERSION = "2"
MAX_RETRY_DELAY = 60
# When another service can take over: one retry at most, and only after a short wait (0.24.0).
SPARE_RETRIES = 1
TOKEN_WAITS = 8  # 2026-12-07: waits for the tokens of the minute, for one batch
SPARE_MAX_DELAY = 5


class Options(object):
    """Settings of one translation.

    ``formality``: "default", "more" (vous) or "less" (tu).
    ``media``: description of the video for context-aware engines
    (title, show, season, episode, year, plot); never sent to classic MT.
    """

    def __init__(self, target, source=None, max_line_length=42, rewrap=True, skip_same_language=True,
                 formality="default", media=None, remove_sdh=False):
        self.target = languages.normalize(target) or target
        self.source = languages.normalize(source) if source else None
        self.max_line_length = int(max_line_length)
        self.rewrap = bool(rewrap)
        self.skip_same_language = skip_same_language
        self.formality = formality or "default"
        self.media = {k: v for k, v in (media or {}).items() if v}
        self.remove_sdh = bool(remove_sdh)

    def signature(self):
        return "v%s|%s|%d|%d|%s|%d" % (FORMAT_VERSION, self.source or "auto", self.max_line_length,
                                       self.rewrap, self.formality, self.remove_sdh)


class Result(object):
    def __init__(self, text, cues, engines_used, detected_source, from_cache, characters, usage=None):
        self.text = text
        self.cues = cues
        self.engines_used = engines_used
        self.detected_source = detected_source
        self.from_cache = from_cache
        self.characters = characters
        self.usage = usage or {}  # characters sent to each engine


class TranslationError(Exception):
    """The file could not be translated. ``code`` identifies the reason."""

    def __init__(self, message, code="failed", cause=None):
        Exception.__init__(self, message)
        self.code = code
        self.cause = cause


class Cancelled(Exception):
    pass


def chunks(texts, max_chars, max_items):
    """Yield ``(start, end)`` ranges of texts respecting both limits."""
    start = 0
    while start < len(texts):
        end = start
        size = 0
        while end < len(texts) and end - start < max_items:
            length = len(texts[end]) + 1
            if end > start and size + length > max_chars:
                break
            size += length
            end += 1
        yield start, end
        start = end


class Translator(object):
    def __init__(self, engines, cache=None, sleep=time.sleep, is_cancelled=None,
                 logger=None, max_retries=3, base_delay=1.0, on_event=None, max_failures=1):
        if not engines:
            raise ValueError("At least one engine is required")
        self.engines = list(engines)
        self.cache = cache
        self.sleep = sleep
        self.is_cancelled = is_cancelled or (lambda: False)
        self.log = logger or logging.getLogger("subtranslate")
        self.max_retries = max_retries
        self.base_delay = base_delay
        self._last_request = {}  # engine id -> time of its last request (for Engine.min_interval)
        # on_event(kind, engine, data): "failed" (data = the error: the engine could not translate a batch),
        # "ok" (first batch translated by an engine in a job), "request" (data = {"lines": n}, a request is
        # being sent) and "wait" (data = {"seconds": s, "reason": "limit" | "retry"}); used to remember
        # unavailable services, to notify, and to show the progress of the first translation (0.27.0).
        self.on_event = on_event
        # Temporary failures in a row (busy, no answer, odd answer) before an engine gives way for the rest
        # of a file when another one follows (setting, 0.29.0; 1 = at the first one).
        self.max_failures = max(1, int(max_failures or 1))

    def _event(self, kind, engine, error=None):
        if self.on_event is None:
            return
        try:
            self.on_event(kind, engine, error)
        except Exception as err:  # never stop a translation for that
            self.log.debug("Event %s of %s not handled: %s", kind, engine.name, err)

    # -- helpers -----------------------------------------------------------
    def _check_cancel(self):
        if self.is_cancelled():
            raise Cancelled()

    def _wait(self, seconds):
        end = time.time() + seconds
        while True:
            self._check_cancel()
            left = end - time.time()
            if left <= 0:
                return
            self.sleep(min(0.5, left))

    def _pace(self, engine):
        """Wait so that two requests of the engine are at least ``min_interval`` seconds apart."""
        interval = getattr(engine, "min_interval", 0) or 0
        last = self._last_request.get(engine.id)
        if interval > 0 and last is not None:
            left = interval - (time.time() - last)
            if left > 0:
                if left >= 1:
                    self._event("wait", engine, {"seconds": left, "reason": "limit"})
                self._wait(left)
        # The service said in its last answer that no request is left until a time (0.27.0).
        left = (getattr(engine, "next_allowed", 0) or 0) - time.time()
        if left > 0:
            left = min(left, MAX_RETRY_DELAY)
            if left >= 1:
                self._event("wait", engine, {"seconds": left, "reason": "limit"})
            self._wait(left)

    def _call(self, engine, texts, start, end, options, detected=None, spare=False):
        """Translate ``texts[start:end]`` with one engine.

        Honours the engine's own limits, sends neighbouring lines as context to
        engines that use it, and retries on rate limits / network errors.
        """
        out = []
        detected = None
        span = texts[start:end]
        for lo, hi in chunks(span, engine.max_chars, engine.max_items):
            a, b = start + lo, start + hi
            n = engine.context_lines
            context = Context(
                before=texts[max(0, a - n):a] if n else None,
                after=texts[b:b + n] if n else None,
                media=options.media,
                formality=options.formality,
                detected=detected,
            )
            attempt = waits = 0
            retries = getattr(engine, "max_retries", self.max_retries)
            if spare:  # another service can take over: do not wait long on this one
                retries = min(retries, SPARE_RETRIES)
            while True:
                self._check_cancel()
                self._pace(engine)
                self._event("request", engine, {"lines": b - a})
                try:
                    result = engine.translate(texts[a:b], options.target, options.source, context)
                    break
                except (RateLimitError, NetworkError) as err:
                    self._last_request[engine.id] = time.time()
                    if getattr(err, "wait_ok", False) and waits < TOKEN_WAITS:
                        # 2026-12-07 (user report, Groq free): the tokens of the minute used up: the service
                        # works, its minute is waited for (also when another service could take over)
                        waits += 1
                        delay = min(err.retry_after or MAX_RETRY_DELAY, MAX_RETRY_DELAY)
                        self.log.info("%s: %s, retry in %.1fs", engine.name, err, delay)
                        self._event("wait", engine, {"seconds": delay, "reason": "limit"})
                        self._wait(delay)
                        continue
                    attempt += 1
                    if attempt > retries:
                        raise
                    delay = getattr(err, "retry_after", None) or self.base_delay * (2 ** (attempt - 1))
                    delay = min(delay, MAX_RETRY_DELAY)
                    if spare and delay > SPARE_MAX_DELAY:
                        raise
                    self.log.info("%s: %s, retry in %.1fs", engine.name, err, delay)
                    self._event("wait", engine, {"seconds": delay, "reason": "retry"})
                    self._wait(delay)
            self._last_request[engine.id] = time.time()
            out.extend(result.texts)
            detected = detected or result.detected_source
        return out, detected

    # -- main entry points --------------------------------------------------
    def start(self, srt_text, options):
        """Prepare a Job that can be translated batch by batch, in any order."""
        return Job(self, srt_text, options)

    def translate_srt(self, srt_text, options, progress=None):
        """Translate a whole SRT text. ``progress(done, total, engine_name)`` is optional."""
        job = self.start(srt_text, options)
        if progress:
            progress(job.done_count, job.total, job.engine_name)
        while not job.complete:
            job.run_next()
            if progress:
                progress(job.done_count, job.total, job.engine_name)
        return job.finalize()


class Job(object):
    """Translation of one subtitle file, batch by batch.

    Batches can be translated in any order (``run_next(position_ms)`` starts
    with the part being watched) and ``render()`` gives a playable SRT at any
    time: cues not translated yet keep their original text.
    """

    def __init__(self, translator, srt_text, options):
        self.translator = translator
        self.options = options
        self.used = []
        self.engine_detected = None
        self.result = None
        self.cache_key = None
        self.usage = {}
        self.failed = {}  # engine name -> error, engines that failed during this job
        self.in_row = {}  # engine name -> temporary failures in a row
        self._reported = set()  # engines whose first success was reported (on_event "ok")
        try:
            srt_text = formats.to_srt(srt_text)  # ASS/SSA and WebVTT are read as SRT
            self.source_cues = subtitle.parse_srt(srt_text)
        except subtitle.SubtitleError as err:
            raise TranslationError(str(err), "invalid_subtitle", err)
        if options.remove_sdh:
            self.source_cues = sdh.clean(self.source_cues)
            if not self.source_cues:
                raise TranslationError("Nothing left after removing annotations", "invalid_subtitle")
        cache = translator.cache
        if cache is not None:
            # The first service of the chain only: enabling another one does not lose the translations made.
            ids = [translator.engines[0].cache_id]
            self.cache_key = cache.key(srt_text, options.target, ids, options.signature())
            cached = cache.get(self.cache_key)
            if cached is not None:
                translator.log.info("Translation found in cache")
                self.cues = subtitle.parse_srt(cached)
                self.texts, self.batches, self.done = [], [], set()
                self.result = Result(cached, len(self.cues), [], None, True, 0)
                return
        self.cues = self.source_cues
        self.segments = segments.build_segments(self.cues)
        self.todo = [s for s in self.segments if s.translate]
        self.texts = [s.text for s in self.todo]
        self.characters = sum(len(t) for t in self.texts)
        self.detected = options.source or langdetect.detect(" ".join(self.texts[:400]))
        if options.skip_same_language and self.detected and languages.same_language(self.detected, options.target):
            raise TranslationError("Subtitle already in the target language", "same_language")
        self.active = list(translator.engines)
        # Batches follow the main engine; others split them further if needed.
        main = translator.engines[0]
        self.batches = list(chunks(self.texts, main.max_chars, main.max_items))
        self.done = set()
        self.resumed = 0
        if cache is not None and self.cache_key:  # 0.39.2~beta17: a translation stopped before its end goes on
            known = cache.get_partial(self.cache_key)
            for segment in self.todo:
                if segment.text in known:
                    segment.translation = known[segment.text]
                    self.resumed += 1
            for index, (start, end) in enumerate(self.batches):
                if all(s.translation is not None for s in self.todo[start:end]):
                    self.done.add(index)
            if self.resumed:
                translator.log.info("Translation continued: %d line(s) translated before", self.resumed)
        self.times = []
        for start, end in self.batches:
            first, last = self.cues[self.todo[start].cue], self.cues[self.todo[end - 1].cue]
            self.times.append((first.start, last.end))

    def adopt(self, other):
        """Reuse the translations already made by ``other`` (same source lines, e.g. the first part of an
        embedded track translated before the whole track was read); returns how many lines."""
        if self.result is not None or other is None:
            return 0
        known = {s.text: s.translation for s in getattr(other, "todo", []) if s.translation is not None}
        count = 0
        for segment in self.todo:
            if segment.translation is None and segment.text in known:
                segment.translation = known[segment.text]
                count += 1
        for index, (start, end) in enumerate(self.batches):
            if all(s.translation is not None for s in self.todo[start:end]):
                self.done.add(index)
        for name in getattr(other, "used", []):
            if name not in self.used:
                self.used.append(name)
        for name, chars in getattr(other, "usage", {}).items():
            self.usage[name] = self.usage.get(name, 0) + chars
        self.engine_detected = self.engine_detected or getattr(other, "engine_detected", None)
        return count

    # -- state ---------------------------------------------------------------
    @property
    def from_cache(self):
        return self.result is not None and self.result.from_cache

    @property
    def complete(self):
        return self.result is not None or len(self.done) == len(self.batches)

    @property
    def total(self):
        return len(self.texts)

    @property
    def done_count(self):
        if self.result is not None and self.result.from_cache:
            return self.total
        done = sum(self.batches[i][1] - self.batches[i][0] for i in self.done)
        # Lines already translated in batches not finished yet: the first part of an embedded track,
        # reused when the whole track is read (0.33.0: the log said "0/256" with 47 lines translated).
        done += sum(1 for i, (start, end) in enumerate(self.batches) if i not in self.done
                    for s in self.todo[start:end] if s.translation is not None)
        return min(done, self.total)

    @property
    def engine_name(self):
        if self.used:
            return self.used[-1]
        return self.active[0].name if getattr(self, "active", None) else ""

    def next_batch(self, position_ms=None):
        """Index of the next batch: the one being watched, then the following ones."""
        remaining = [i for i in range(len(self.batches)) if i not in self.done]
        if not remaining:
            return None
        if position_ms is not None:
            for i in remaining:
                if self.times[i][1] >= position_ms - 5000:
                    return i
        return remaining[0]

    def covered_until(self, position_ms):
        """End time (ms) of the translated part that starts at ``position_ms``.

        Returns ``position_ms`` when the part being watched is not translated yet,
        and a huge value when everything after ``position_ms`` is translated.
        """
        if self.complete:
            return float("inf")
        covered = position_ms
        for i, (start, end) in enumerate(self.times):
            if end < position_ms:
                continue
            if i not in self.done:
                # Gaps without subtitles before an untranslated batch are fine.
                return max(covered, start - 1)
            covered = end
        return float("inf")

    # -- work ------------------------------------------------------------------
    def run_next(self, position_ms=None):
        """Translate one batch; returns its index (None when nothing is left)."""
        index = self.next_batch(position_ms)
        if index is None:
            return None
        start, end = self.batches[index]
        translator = self.translator
        last_error = None
        for engine in list(self.active):
            spare = engine is not self.active[-1]
            try:
                translated, detected = translator._call(engine, self.texts, start, end, self.options,
                                                        self.detected, spare=spare)
            except Cancelled:
                raise
            except FATAL_ERRORS as err:
                translator.log.warning("%s disabled for this file: %s", engine.name, err)
                self.active.remove(engine)
                self._failed(engine, err)
                last_error = err
                continue
            except (EngineError, NetworkError) as err:
                translator.log.warning("%s failed on a batch: %s", engine.name, err)
                last_error = err
                self._failed(engine, err)
                self.in_row[engine.name] = self.in_row.get(engine.name, 0) + 1
                if spare and self.in_row[engine.name] >= translator.max_failures:
                    # Failed too many times in a row: the next service does the rest of this file.
                    translator.log.warning("%s disabled for this file after %d failure(s) in a row: %s",
                                           engine.name, self.in_row[engine.name], err)
                    self.active.remove(engine)
                continue
            self.in_row.pop(engine.name, None)
            for segment, text in zip(self.todo[start:end], translated):
                segment.translation = text
            self.engine_detected = self.engine_detected or detected
            if engine.name not in self.used:
                self.used.append(engine.name)
            if engine.name not in self._reported:
                self._reported.add(engine.name)
                translator._event("ok", engine)
            self.done.add(index)
            self.usage[engine.name] = self.usage.get(engine.name, 0) + sum(len(t) for t in self.texts[start:end])
            self._keep_partial()
            return index
        code = getattr(last_error, "code", None) or ("network" if isinstance(last_error, NetworkError) else "failed")
        raise TranslationError(str(last_error or "No engine available"), code, last_error)

    def _keep_partial(self):
        """0.39.2~beta17: the lines translated so far, kept until the end (then the whole file is cached)."""
        cache = self.translator.cache
        if cache is None or not self.cache_key or self.complete:
            return
        cache.put_partial(self.cache_key, {s.text: s.translation for s in self.todo if s.translation is not None})

    def _failed(self, engine, err):
        self.failed[engine.name] = err
        self.translator._event("failed", engine, err)

    def render(self):
        """Current SRT text (untranslated cues keep their original text)."""
        if self.result is not None:
            return self.result.text
        options = self.options
        cues = segments.assemble(self.cues, self.segments, options.max_line_length, options.rewrap)
        return subtitle.compose_srt(cues)

    def finalize(self):
        """Once complete: final checks, cache, Result."""
        if self.result is not None:
            return self.result
        if not self.complete:
            raise ValueError("Job not complete")
        options = self.options
        detected = options.source or self.engine_detected or self.detected
        if options.skip_same_language and detected and languages.same_language(detected, options.target):
            raise TranslationError("Subtitle already in the target language", "same_language")
        text = self.render()
        cache = self.translator.cache
        if cache is not None:
            cache.put(self.cache_key, text)
        self.result = Result(text, len(self.cues), self.used, detected, False, self.characters, self.usage)
        return self.result
