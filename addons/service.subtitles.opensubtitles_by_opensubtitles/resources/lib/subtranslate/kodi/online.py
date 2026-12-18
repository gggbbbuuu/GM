# -*- coding: utf-8 -*-
"""Online subtitle search for the subtitle dialog and the service."""
import hashlib
import json
import logging
import re
import time

from .. import formats, languages, matching, providers, subtitle
from . import ADDON_ID
from .common import colored, ensure_dir, error_message, home_window, lang_name, notify, tr, write_text, remember, remembered

log = logging.getLogger("subtranslate")

DOWNLOAD_DIR = "special://temp/subtranslate/downloads/"
MAX_RESULTS = 25
CACHE_PROPERTY = "%s.searchcache" % ADDON_ID
CACHE_MINUTES = 30  # default of the "search_memory" setting (minutes; 0 = results never kept)
# OpenSubtitles.org ref -> OpenSubtitles.com ref of the same release, of the searches of this Kodi session
TWINS_PROPERTY = "%s.comtwins" % ADDON_ID
TWINS_KEPT = 500  # the latest ones


class SearchOutcome(object):
    """Results of an online search, with what was searched and each source's status."""

    def __init__(self, media, results=None, statuses=None, reason=None, langs=None, all_results=None,
                 elapsed=None, cached_at=None):
        self.media = media
        self.elapsed = elapsed  # seconds taken by the search
        self.missing = []  # sources not searched: their personal API key is not configured
        self.switched_off = []  # [(provider, next attempt)]: switched off after repeated failures
        self.cached_at = cached_at  # time of the search when the results come from the memory
        self.langs = langs or []
        self.results = results or []
        self.all_results = all_results if all_results is not None else self.results  # not truncated
        self.statuses = statuses or []
        self.reason = reason  # why nothing could be searched (string id), or None

    def summary(self, colors=True):
        """``OpenSubtitles 4 · SubDL N/A · Addic7ed 3`` (one entry per configured source)."""
        parts = []
        for status in self.statuses:
            name = colored(status.provider.name, status.provider.color) if colors else status.provider.name
            parts.append("%s %s" % (name, status_text(status, short=True)))
        return " · ".join(parts)

    def describe_media(self):
        media = self.media
        if media is None:
            return "?"
        text = media.describe() or "?"
        if media.imdb:
            text += " · IMDb %s" % media.imdb
        return text

    def no_result_message(self):
        """Why the list has no online result (None when there are results)."""
        if self.results:
            return None
        if self.reason:
            return tr(self.reason)
        if self.missing:  # reminder: more sources with free API keys
            return tr(32840)
        return "%s - %s" % (tr(32506), self.summary(colors=False))


def right_title(results):
    """``results`` without the subtitles of another title (``tier``, set by the ranking), for the automatic
    choices; all of them when none has the right title."""
    right = [r for r in results if not (r.get("tier") if isinstance(r, dict) else getattr(r, "tier", 0))]
    return right or list(results)


SUITABLE_MATCH = 4  # match score (title, year or episode) when the version of the video is unknown


def suitable(result, media):
    """Automatic mode and "Best match" of the results (0.40.8~beta1): a subtitle of the same version as the video
    (sync icon, or same group / source / resolution); when the name of the video tells nothing of its version,
    one matching its title. 2026-12-16: never a forced subtitle (a few lines in a foreign language only)."""
    if matching.forced_name(getattr(result, "release", ""), media):
        return False
    if result.sync:
        return True
    video_name = (getattr(media, "filename", "") if media is not None else "") or ""
    if any(matching.release_signature(video_name)):
        return matching.same_release(video_name, result.release)
    return getattr(result, "match", getattr(result, "score", 0)) >= SUITABLE_MATCH

def close_version(result, media):
    """2026-12-10 (Graylog: 69 % of the automatic mode's failures had subtitles of other versions only): a subtitle
    of another version from the same source (WEB with WEB, Blu-ray with Blu-ray...), whatever its group or resolution:
    most likely the same timing. The source family ("web", "bluray"...), else "". 2026-12-16: only a subtitle whose
    name says the very video (``matching.same_video``: not "1080p.BluRay.x265-GRP" alone, not a forced one)."""
    video_name = (getattr(media, "filename", "") if media is not None else "") or ""
    source = matching.release_signature(video_name)[1]
    release = getattr(result, "release", "") or ""
    if source and matching.release_signature(release)[1] == source and matching.same_video(release, media):
        return source
    return ""


def loose_version(result, media):
    """2026-12-16 (user request: the close versions were too strict): a subtitle of another version, whatever its
    source, whose name says the very video (title, episode, year; not forced, not another cut). Never used unless
    its timing is confirmed on a reference of the video (``sync.estimate``)."""
    return not close_version(result, media) and matching.same_video(getattr(result, "release", "") or "", media)


def closeness(result, media):
    """Sort key of the other versions, closest first: same group, same source, same resolution, then the most
    downloaded."""
    video = matching.release_signature((getattr(media, "filename", "") if media is not None else "") or "")
    own = matching.release_signature(getattr(result, "release", "") or "")
    same = [bool(a) and a == b for a, b in zip(own, video)]
    return (not same[0], not same[1], not same[2], -(getattr(result, "downloads", 0) or 0))


def close_label(result, media):
    """What the messages call another version: its source ("WEB", "Blu-ray"...), else its group, else "?"."""
    group, source, _ = matching.release_signature(getattr(result, "release", "") or "")
    return SOURCE_LABELS.get(source) or (group.upper() if group else "?")


SOURCE_LABELS = {"web": "WEB", "bluray": "Blu-ray", "hdtv": "HDTV", "dvd": "DVD"}


def status_text(status, short=False):
    if status.state == "ok":
        return str(status.count) if short else tr(32512, status.provider.name, status.count)
    if status.state == "na" and status.message == "too_slow":
        return tr(32773) if short else tr(32774, status.provider.name, providers.SEARCH_DEADLINE)
    if status.state == "na" and status.message == "stopped":
        return tr(32775) if short else tr(32776, status.provider.name)
    if status.state == "na":
        return tr(32502) if short else tr(32513, status.provider.name, tr(32514))
    if status.state == "not_applicable":
        reason = tr(NOT_APPLICABLE_REASONS.get(status.message, 32503))
        return reason if short else "%s: %s" % (status.provider.name, reason)
    return tr(32539) if short else tr(32515, status.provider.name, status.message)


def media_is_typed(media):
    """True for a manual search (text typed by the user, not the video playing)."""
    return getattr(media, "typed", False)


NOT_APPLICABLE_REASONS = {"movie": 32503, "no_fingerprint": 32710, "series": 32832, "no_imdb": 32833,
                          "greek_only": 32857}


MAX_LANGUAGES = 6  # languages searched at most (each one costs a request on some sources)
# "Search other languages": languages with many subtitles, searched only when the user asks for it.
WIDE_LANGUAGES = ("en", "es", "pt-BR", "de", "it", "nl", "pl", "ru", "tr", "ar", "pt-PT", "zh-CN", "ja", "ko", "sv")
MAX_WIDE = 8


def _unique(langs, exclude=()):
    out = []
    for lang in langs:
        if lang and not any(languages.same_language(lang, l) for l in list(exclude) + out):
            out.append(lang)
    return out


def target_languages(settings, target, kodi_langs=None):
    """Languages read without translation: the preferred one, then Kodi's "Languages to download
    subtitles for" (Kodi settings > Player > Language)."""
    if kodi_langs is None:
        from .common import kodi_download_languages

        kodi_langs = kodi_download_languages()
    return _unique([target] + list(kodi_langs))


def source_languages(settings, target, audio=None):
    """Languages searched to translate from: the language of the audio when known (even when it is read
    too: it is the language of the dialogues), otherwise English; then the additional source languages
    of the settings; then English, always offered (the language with by far the most subtitles, also when it is
    read: a film in Korean gets English subtitles to translate). Never the target itself."""
    first = audio if audio and not languages.same_language(audio, target) else "en"
    return _unique([first] + list(getattr(settings, "source_languages", []) or []) + ["en"], exclude=[target])


def search_languages(settings, target, audio=None, kodi_langs=None):
    """Languages searched: those read without translation, then the source languages
    (``MAX_LANGUAGES`` at most)."""
    langs = _unique(target_languages(settings, target, kodi_langs) + source_languages(settings, target, audio))
    return langs[:MAX_LANGUAGES]


def wide_languages(searched):
    """Languages of "Search other languages": common subtitle languages not searched yet."""
    return _unique(WIDE_LANGUAGES, exclude=searched)[:MAX_WIDE]


def _cache_key(media, target, langs, instances):
    return json.dumps([media.describe(), media.imdb, media.filename, media_is_typed(media), target, langs,
                       sorted(p.id for p in instances)])


def _save(key, outcome):
    def result(r):
        return {"provider": r.provider, "ref": r.ref, "language": r.language, "release": r.release,
                "hi": r.hearing_impaired, "downloads": r.downloads, "name": r.name, "score": r.score,
                "sync": r.sync, "tier": getattr(r, "tier", 0), "com_ref": getattr(r, "com_ref", ""),
                "hash": r.hash_match}

    data = {"key": key, "time": time.time(), "elapsed": outcome.elapsed,
            "results": [result(r) for r in outcome.all_results],
            "statuses": [{"provider": s.provider.id, "state": s.state, "count": s.count, "message": s.message,
                          "elapsed": s.elapsed} for s in outcome.statuses]}
    home_window().setProperty(CACHE_PROPERTY, json.dumps(data))


def _load(key, media, langs, instances, minutes=CACHE_MINUTES):
    try:
        data = json.loads(home_window().getProperty(CACHE_PROPERTY) or "{}")
    except ValueError:
        return None
    if data.get("key") != key or time.time() - data.get("time", 0) > minutes * 60:
        return None
    by_id = {p.id: p for p in instances}
    results = []
    for item in data.get("results", []):
        r = providers.SubtitleResult(item["provider"], item["ref"], item["language"], item["release"],
                                     item.get("hi"), item.get("downloads"), item.get("name"))
        r.score, r.sync = item.get("score", 0), item.get("sync", False)
        r.tier = item.get("tier", 0)
        r.com_ref = item.get("com_ref", "")
        r.hash_match = item.get("hash", False)
        results.append(r)
    statuses = [providers.SourceStatus(by_id[s["provider"]], s["state"], s["count"], s["message"], s["elapsed"])
                for s in data.get("statuses", []) if s["provider"] in by_id]
    return SearchOutcome(media, results[:MAX_RESULTS], statuses, langs=langs, all_results=results,
                         elapsed=data.get("elapsed"), cached_at=data["time"])


def _record_health(statuses, max_failures=None):
    """Fragile sources: count the failures in a row (switched off after too many)."""
    from . import health

    for status in statuses:
        if not getattr(status.provider, "auto_disable", False) or status.message == "stopped":
            continue
        ok = status.state in ("ok", "not_applicable")
        if health.record(status.provider.id, ok, max_failures):
            notify(tr(32853, status.provider.name, health.RETRY_HOURS), time_ms=8000, in_box=True)


def _download_health(provider, ok, max_failures=None):
    if getattr(provider, "auto_disable", False):
        from . import health

        if health.record(provider.id, ok, max_failures):
            notify(tr(32853, provider.name, health.RETRY_HOURS), time_ms=8000, in_box=True)


def clear_cache():
    home_window().clearProperty(CACHE_PROPERTY)


def search(settings, media, target, audio=None, progress=None, use_cache=True, langs=None):
    """SearchOutcome for ``media`` (results ranked, best first).

    Results are remembered for ``settings.search_memory`` minutes (same video,
    languages and sources; 0 = never). ``progress``: object with ``start(total)``, ``update(statuses,
    total)``, ``stopped()`` and ``close()`` (window shown during the search).
    """
    if not settings.online_enabled:
        return SearchOutcome(media, reason=32509)
    if media is None or not (media.imdb or media.title or media.show):
        return SearchOutcome(media, reason=32508)
    instances = settings.providers()
    missing = settings.missing_keys() if hasattr(settings, "missing_keys") else []
    switched_off = settings.switched_off() if hasattr(settings, "switched_off") else []
    if not instances:
        outcome = SearchOutcome(media, reason=32507)
        outcome.missing, outcome.switched_off = missing, switched_off
        return outcome
    wide = langs is not None  # "Search other languages": the given languages, never remembered
    if not wide:
        langs = search_languages(settings, target, audio)
    else:
        use_cache = False
    key = _cache_key(media, target, langs, instances)
    minutes = getattr(settings, "search_memory", CACHE_MINUTES)
    if use_cache and minutes > 0:
        cached = _load(key, media, langs, instances, minutes)
        if cached is not None:
            cached.missing, cached.switched_off = missing, switched_off
            log.debug("Online search for %s: results from %d s ago", media.describe(), time.time() - cached.cached_at)
            return _opensubtitles_limit(settings, cached)
    # 0.39.2~beta8: OpenSubtitles is asked by the fingerprint too (subtitles made for this very file)
    if not media.filehash and not media_is_typed(media) and any(p.id in ("bsplayer", "opensubtitles")
                                                                 for p in instances):
        from . import finder

        # Computed by BSPlayer in its own thread: the other sources do not wait for it.
        media.fingerprint_loader = lambda: finder.video_fingerprint(finder.playing_video())
    started = time.time()
    for provider in instances:
        provider.target = target  # sources for one language only (SubzTV: Greek) ask for it
    if progress is not None:
        progress.start(len([p for p in instances if p.configured]))
    try:
        results, statuses = providers.search_all(
            instances, media, langs,
            on_update=progress.update if progress is not None else None,
            should_stop=progress.stopped if progress is not None else None)
    finally:
        if progress is not None:
            progress.close()
    _record_health(statuses, getattr(settings, "source_failures", None))
    ranked = providers.rank(results, media, target,
                            "prefer" if getattr(settings, "hi_mode", "") == "prefer" else settings.prefer_no_hi, _provider_order(instances),
                            language_order=source_languages(settings, target, audio))
    ranked = _com_after_org(ranked)
    _remember_twins(ranked)
    elapsed = time.time() - started
    log.info("Online search for %s: %d result(s) in %.1f s - %s", media.describe(), len(ranked), elapsed,
             ", ".join("%s %s %.1fs" % (s.provider.name, s.state, s.elapsed or 0) for s in statuses))
    outcome = SearchOutcome(media, ranked[:MAX_RESULTS], statuses, langs=langs, all_results=ranked,
                            elapsed=elapsed)
    outcome.missing = missing
    outcome.switched_off = settings.switched_off() if hasattr(settings, "switched_off") else []
    if minutes > 0 and not wide and not any(s.message == "stopped" for s in statuses):
        _save(key, outcome)
    return _opensubtitles_limit(settings, outcome)


def _provider_order(instances):
    """Source order for equal results: OpenSubtitles.org before OpenSubtitles.com (user decision,
    0.35.0~beta6: the downloads of OpenSubtitles.com are counted), so the same subtitle is kept from .org."""
    order = [p.id for p in instances]
    if "opensubtitles" in order and "opensubtitles_org" in order:
        order.remove("opensubtitles_org")
        order.insert(order.index("opensubtitles"), "opensubtitles_org")
    return order


def _com_after_org(results):
    """OpenSubtitles.com results listed after those of OpenSubtitles.org (user decision, 0.35.0~beta6); the
    other sources keep their places."""
    org = [i for i, r in enumerate(results) if r.provider == "opensubtitles_org"]
    if not org:
        return results
    last = org[-1]
    moved = [r for r in results[:last] if r.provider == "opensubtitles"]
    return [r for r in results[:last + 1] if r.provider != "opensubtitles"] + moved + results[last + 1:]


def _opensubtitles_limit(settings, outcome):
    """OpenSubtitles' downloads of the day used (0.35.0): its results stay listed, after the other
    sources' (stable sort), until the reset time; the results line says so."""
    outcome.os_limit = None
    try:
        provider = settings.provider("opensubtitles")
        quota = provider.quota()
    except Exception:
        return outcome
    if quota and quota.get("remaining", 1) <= 0:
        outcome.os_limit = quota.get("reset")
        outcome.results.sort(key=lambda r: r.provider == "opensubtitles")
        if outcome.all_results is not outcome.results:
            outcome.all_results.sort(key=lambda r: r.provider == "opensubtitles")
    return outcome


def reset_text(reset):
    """Local time of a quota reset: "21:00", or "tomorrow 01:00"."""
    if not reset:
        return "?"
    when = time.strftime("%H:%M", time.localtime(reset))
    return when if time.localtime(reset)[:3] == time.localtime()[:3] else tr(33231, when)


def details_text(outcome):
    """Text of the "search details" window."""
    lines = [tr(32511, outcome.describe_media())]
    if outcome.langs:
        lines.append(tr(32545, ", ".join(lang_name(l) for l in outcome.langs)))
    lines.append("")
    if outcome.reason:
        lines.append(tr(outcome.reason))
    if outcome.cached_at:
        lines.append(tr(32778, int((time.time() - outcome.cached_at) // 60)))
    if outcome.elapsed is not None:
        lines.append(tr(32777, "%.1f" % outcome.elapsed))
    for status in outcome.statuses:
        timing = " (%.1f s)" % status.elapsed if status.elapsed else ""
        app_key = " - %s" % tr(32842) if getattr(status.provider, "uses_app_key", False) else ""
        lines.append("- " + status_text(status) + timing + app_key)
    if any(getattr(st.provider, "id", "") == "opensubtitles" for st in outcome.statuses):
        provider = next(st.provider for st in outcome.statuses if getattr(st.provider, "id", "") == "opensubtitles")
        try:
            lines.append("  OpenSubtitles: " + opensubtitles_left_text(provider))
        except Exception as err:  # never lose the details for this line
            log.debug("OpenSubtitles downloads left: %s", err)
    for provider in outcome.missing:
        lines.append("- " + tr(32834, provider.name))
    for provider, retry in outcome.switched_off:
        from . import health

        lines.append("- " + tr(32852, provider.name, health.state(provider.id)[0] or health.MAX_FAILURES,
                               time.strftime("%d/%m %H:%M", time.localtime(retry))))
    if outcome.missing:
        lines += ["", tr(32835)]
    if outcome.results:
        lines.append("")
        for result in outcome.results[:10]:
            lines.append("  [%s] %s · %s" % (result.provider, lang_name(result.language), result.release))
    return "\n".join(lines)


def origin_label(provider_name, release, language):
    """``Addic7ed · The.Show.S01E02.HDTV (English)``."""
    return "%s · %s (%s)" % (provider_name, release, lang_name(language))


def _twins():
    try:
        data = json.loads(home_window().getProperty(TWINS_PROPERTY) or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _remember_twins(results):
    """Keep, for the downloads (separate runs of the add-on), the OpenSubtitles.com copies left out of the list."""
    found = {r.ref: r.com_ref for r in results if r.provider == "opensubtitles_org" and r.com_ref}
    if not found:
        return
    twins = {ref: twin for ref, twin in _twins().items() if ref not in found}
    twins.update(found)
    home_window().setProperty(TWINS_PROPERTY, json.dumps(dict(list(twins.items())[-TWINS_KEPT:])))


def _from_com(settings, ref, language, name, media):
    """The same release from OpenSubtitles.com, after a failed download from OpenSubtitles.org."""
    log.info("Same release asked from OpenSubtitles.com")
    path = fetch(settings, "opensubtitles", ref, language, name, media)
    if path:
        notify(tr(32858), time_ms=6000, in_box=True)
    return path


def fetch(settings, provider_id, ref, language, name, media=None):
    """Download a result to a local .srt file; returns its path or None (error notified). A failed download from
    OpenSubtitles.org is replaced at once by the copy of OpenSubtitles.com, when the search found one."""
    twin = _twins().get(ref) if provider_id == "opensubtitles_org" else None
    provider = settings.provider(provider_id)
    result = providers.SubtitleResult(provider_id, ref, language, name)
    try:
        try:
            data = provider.download(result, media)
            text, _ = formats.decode(data)  # ASS/SSA/VTT converted to SRT
            subtitle.parse_srt(text)  # validates the file
        except (providers.ProviderQuotaError, providers.ProviderAuthError):
            raise
        except Exception:
            _download_health(provider, False, getattr(settings, "source_failures", None))
            raise
        _download_health(provider, True, getattr(settings, "source_failures", None))
    except providers.ProviderQuotaError:
        if provider_id == "opensubtitles":
            _opensubtitles_exhausted(provider)
        else:
            notify(tr(32413, provider.name), error=True, time_ms=8000, in_box=True)
        return None
    except providers.ProviderAccountRequired:
        notify(tr(32843, provider.name), error=True, time_ms=10000, in_box=True)
        return None
    except providers.ProviderAuthError:
        notify("%s: %s" % (provider.name, tr(32210)), error=True, time_ms=8000, in_box=True)
        return None
    except subtitle.SubtitleError:
        if twin:
            log.warning("Download from %s failed: not a subtitle", provider_id)
            return _from_com(settings, twin, language, name, media)
        notify(error_message("invalid_subtitle"), error=True, in_box=True)
        return None
    except Exception as err:
        log.warning("Download from %s failed: %s", provider_id, err)
        if twin:
            return _from_com(settings, twin, language, name, media)
        notify(tr(32414, str(err)), error=True, time_ms=8000, in_box=True)
        return None
    if provider_id == "opensubtitles":
        _opensubtitles_left(provider)
    # The file keeps the name of its release (used for the names shown in Kodi), in its own folder.
    digest = hashlib.sha1(("%s|%s" % (provider_id, ref)).encode("utf-8")).hexdigest()[:10]
    folder = "%s%s/" % (DOWNLOAD_DIR, digest)
    ensure_dir(folder)
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", name or "").strip(" .")[:90] or provider_id
    path = "%s%s.%s.srt" % (folder, stem, language or "und")
    write_text(path, text)
    return path


def _opensubtitles_left(provider):
    """Nothing said before the limit (user decision, 0.35.0~beta2): the Sources tab explains it."""
    return


def _opensubtitles_exhausted(provider):
    """The downloads of the day are used: a notification. Without an account, the first time only, it
    suggests a free one; afterwards it only says when they come back (user decisions, 0.35.0)."""
    reset = reset_text((provider.quota() or {}).get("reset"))
    if provider.username or remembered("os_account_offered"):
        notify(tr(33228, reset), error=True, time_ms=10000, in_box=True)
        return
    remember("os_account_offered")
    notify(tr(33227, reset), error=True, time_ms=15000, in_box=True)


def opensubtitles_left_text(provider, ask=False):
    """Downloads left today (0.35.0): with an account, asked to OpenSubtitles when ``ask`` ("Test"), else
    the last number known; without one, the number given by the last download (OpenSubtitles tells it
    only then)."""
    quota = provider.quota() if hasattr(provider, "quota") else {}
    reset = (" - " + tr(33238, reset_text(quota["reset"]))) if quota.get("reset") else ""
    if getattr(provider, "username", ""):
        level, allowed = (provider.account_info() or (None, None))
        if ask:
            level, remaining, allowed = provider.user_info() or (level, None, allowed)
            quota = provider.quota() or quota
        remaining = quota.get("remaining")
        if remaining is None:
            return tr(33232, level or "?", allowed if allowed is not None else "?")
        return tr(33236, level or "?", max(0, remaining), allowed if allowed is not None else "?") + reset
    if quota:
        return tr(33237, max(0, quota.get("remaining", 0)), 5) + reset
    return tr(33233)

