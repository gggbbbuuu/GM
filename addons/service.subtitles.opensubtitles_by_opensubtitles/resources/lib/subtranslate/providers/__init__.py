# -*- coding: utf-8 -*-
"""Online subtitle search across several providers."""
import logging
import math
import threading
import time

from .. import languages, matching
from .base import (  # noqa: F401
    Provider,
    ProviderAccountRequired,
    ProviderAuthError,
    ProviderError,
    ProviderNotApplicable,
    ProviderQuotaError,
    ProviderUnavailable,
    SubtitleResult,
    extract_subtitle,
)
from .bsplayer import BSPlayerProvider
from .gestdown import GestdownProvider
from .opensubtitles import OpenSubtitlesProvider
from .opensubtitles_org import OpenSubtitlesOrgProvider
from .subdl import SubDLProvider
from .subsource import SubSourceProvider
from .subztv import SubzTVProvider
from .yify import YifyProvider

PROVIDERS = {
    OpenSubtitlesProvider.id: OpenSubtitlesProvider,
    SubDLProvider.id: SubDLProvider,
    SubSourceProvider.id: SubSourceProvider,
    YifyProvider.id: YifyProvider,
    OpenSubtitlesOrgProvider.id: OpenSubtitlesOrgProvider,
    GestdownProvider.id: GestdownProvider,
    BSPlayerProvider.id: BSPlayerProvider,
    SubzTVProvider.id: SubzTVProvider,
}

log = logging.getLogger("subtranslate")

COUNTED_DOWNLOADS = ("opensubtitles",)  # sources with a daily download limit
TITLE_SAME = 0.75  # similarity from which the title of a subtitle is the title of the video


def create(provider_id, config=None, http=None):
    return PROVIDERS[provider_id](config or {}, http=http)


class SourceStatus(object):
    """Outcome of the search on one provider.

    ``state``: "ok" (``count`` results), "na" (site unreachable, or too slow:
    ``message`` "too_slow" / "stopped"), "error" (``message``: invalid key,
    quota...), "not_applicable" (``message``: reason code, e.g. a TV-only
    provider for a movie). ``elapsed``: seconds taken by the provider.
    """

    def __init__(self, provider, state, count=0, message="", elapsed=None):
        self.provider = provider
        self.state = state
        self.count = count
        self.message = message
        self.elapsed = elapsed

    def __repr__(self):
        return "SourceStatus(%s, %s, %d)" % (self.provider.id, self.state, self.count)


def _is_unreachable(err):
    from ..http import NetworkError

    return isinstance(err, (NetworkError, ProviderUnavailable))


SEARCH_DEADLINE = 8  # seconds: the list is shown with what arrived, slow sources are marked


def search_all(providers, media, langs, timeout=SEARCH_DEADLINE, on_update=None, should_stop=None):
    """Search providers in parallel; returns ``(results, statuses)``.

    ``on_update(statuses_so_far, total)`` is called (in the calling thread) each
    time a provider answers; ``should_stop()`` returning True shows the results
    received so far without waiting for the others ("show now"). Providers that
    are not configured (missing mandatory key) are skipped and get no status.
    """
    results = []
    statuses = {}
    lock = threading.Lock()
    changed = threading.Event()

    def worker(provider):
        started = time.time()
        try:
            found = provider.search(media, langs)
            status = SourceStatus(provider, "ok", len(found), elapsed=time.time() - started)
        except ProviderNotApplicable as err:
            found, status = [], SourceStatus(provider, "not_applicable", 0, err.reason, time.time() - started)
        except Exception as err:  # one provider failing must not stop the others
            log.warning("%s search failed: %s", provider.name, err)
            state = "na" if _is_unreachable(err) else "error"
            found, status = [], SourceStatus(provider, state, 0, str(err), time.time() - started)
        with lock:
            if provider.id not in statuses:  # not already given up (too slow)
                results.extend(found)
                statuses[provider.id] = status
        changed.set()

    ordered = []
    running = []
    for provider in providers:
        if not provider.configured:
            continue
        ordered.append(provider)
        if not provider.applicable(media):
            statuses[provider.id] = SourceStatus(provider, "not_applicable", 0,
                                                 provider.not_applicable_reason(media), 0.0)
            continue
        thread = threading.Thread(target=worker, args=(provider,))
        thread.daemon = True
        thread.start()
        running.append(provider)
    deadline = time.time() + timeout
    reason = "too_slow"
    while True:
        with lock:
            done = [p for p in ordered if p.id in statuses]
            snapshot = [statuses[p.id] for p in done]
        if on_update is not None:
            on_update(snapshot, len(ordered))
        if len(done) == len(ordered):
            break
        if should_stop is not None and should_stop():
            reason = "stopped"
            break
        if time.time() >= deadline:
            break
        changed.wait(min(0.2, max(0.0, deadline - time.time())))
        changed.clear()
    with lock:
        for provider in ordered:
            if provider.id not in statuses:
                log.info("%s: no answer after %.1f s (%s)", provider.name, timeout, reason)
                statuses[provider.id] = SourceStatus(provider, "na", 0, reason, time.time() - deadline + timeout)
        return list(results), [statuses[p.id] for p in ordered]


def rank(results, media, target, prefer_no_hi=True, provider_order=None, language_order=None):
    """Drop results of another episode, merge duplicates and sort, best first.

    Subtitles already in the target language come first (no translation
    needed), then the others by match with the video; for an equal match, the
    languages in ``language_order`` first (audio, Kodi's list...), then
    popularity and provider. A release present on several providers is kept
    once (best provider).
    """
    preferred = [languages.normalize(l) for l in (language_order or []) if l]
    order = provider_order or list(PROVIDERS)
    release_words = media.release_words if media is not None else set()
    kept = []
    for result in results:
        if not result.language:
            continue
        score = matching.match_score(result.release, media)
        if score is None:
            continue
        if release_words:
            sub_words = set(matching.words(result.release))
            common = release_words & sub_words
            group = media.release_group
            result.sync = result.sync or len(common) >= min(3, len(release_words)) or (
                bool(group) and group in sub_words and len(common) >= 2)
        # The match with the video comes first (title, year, episode, release); the hearing-impaired preference only
        # orders results of an equal match, it must not put the right title below another film.
        result.match = score
        # Tier of the title, before the language: a subtitle of another film must not come before the right
        # one because it is in the target language (Greek) and the right one is in another language read (English).
        similarity = matching.title_similarity(result.release, media) if media is not None else None
        result.tier = 1 if similarity is not None and similarity < TITLE_SAME else 0
        # 0.40.9~beta2: True (avoid), False (no preference) or "prefer"
        prefer = prefer_no_hi == "prefer"
        result.hi = 1 if prefer_no_hi and bool(result.hearing_impaired) != prefer else 0
        if prefer_no_hi and result.hearing_impaired:
            score += 2 if prefer else -2
        score += min(3.0, math.log10(1 + result.downloads))
        result.score = score
        kept.append(result)

    def key(result):
        direct = 0 if languages.same_language(result.language, target) else 1
        position = order.index(result.provider) if result.provider in order else len(order)
        lang = languages.normalize(result.language)
        preference = next((i for i, l in enumerate(preferred) if languages.same_language(l, lang)), len(preferred))
        # 2026-12-07 (SubTranslate 0.43.6, our order): the language of the target (Greek, not English) first, and in it
        # the subtitles made for this video (sync icon) before the others
        return (result.tier, direct, not result.sync, -result.match, result.hi, preference, -result.score, position)

    unique = []
    seen = {}  # signature -> place in ``unique``
    for result in sorted(kept, key=key):
        signature = (languages.normalize(result.language), " ".join(matching.words(result.release)),
                     result.hearing_impaired)
        if signature in seen:
            # The same release from several sources: the downloads of OpenSubtitles.com are counted per day, so a
            # source without that limit (SubzTV, OpenSubtitles.org...) takes its place in the list.
            place = seen[signature]
            other = result
            if unique[place].provider in COUNTED_DOWNLOADS and result.provider not in COUNTED_DOWNLOADS:
                other, unique[place] = unique[place], result
            # The OpenSubtitles.com copy left out of the list is kept aside: downloaded if OpenSubtitles.org fails.
            kept_one = unique[place]
            if kept_one.provider == "opensubtitles_org" and other.provider == "opensubtitles":
                kept_one.com_ref = kept_one.com_ref or other.ref
            continue
        seen[signature] = len(unique)
        unique.append(result)
    return unique


def stars(result):
    """0-5 rating shown in Kodi's subtitle dialog."""
    if result.sync:
        return 5
    return max(0, min(5, int(round(result.score / 4.0))))
