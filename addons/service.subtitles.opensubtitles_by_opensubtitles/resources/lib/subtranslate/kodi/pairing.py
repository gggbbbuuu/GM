# -*- coding: utf-8 -*-
"""Bilingual without translation: an existing subtitle in each language, synchronised.

The subtitle in the user's language gives the timing; the subtitle in the
language of the audio is aligned on it (``sync.estimate``: offset and speed)
and its lines are paired with the reference ones (``sync.pair``). If no
candidate is synchronised enough, the original is translated as usual.
"""
import json
import logging

import xbmcgui

from .. import filenames, formats, languages, matching, sync
from . import ADDON_ID, finder, online
from .common import (
    ADDON_NAME,
    add_history,
    ensure_dir,
    home_window,
    lang_name,
    notify,
    read_bytes,
    remember_output,
    tr,
    write_both_outputs,
)

log = logging.getLogger("subtranslate")

RESULTS_PROPERTY = "%s.lastresults" % ADDON_ID
TEMP_DIR = "special://temp/subtranslate/"
MAX_EACH = 10  # candidates kept per language
MAX_SOURCES = 3  # originals downloaded at most in automatic mode (download quotas)
UNLIMITED_FIRST = ("opensubtitles",)  # sources with a small daily download quota: tried last


def remember_results(outcome, target, audio):
    """Keep the results of the search for the "download" call (a separate run of the add-on)."""
    results = [{"provider": r.provider, "ref": r.ref, "language": r.language, "release": r.release,
                "sync": r.sync, "hi": r.hearing_impaired, "downloads": r.downloads,
                "tier": getattr(r, "tier", 0), "com_ref": getattr(r, "com_ref", "")} for r in outcome.all_results]
    home_window().setProperty(RESULTS_PROPERTY, json.dumps({"target": target, "audio": audio,
                                                            "langs": list(outcome.langs or []),
                                                            "results": results,
                                                            "video": finder.playing_video() or ""}))


def stored_results():
    """Results of the last search (ranked), as SubtitleResult objects."""
    from .. import providers

    results = []
    for item in _stored().get("results") or []:
        r = providers.SubtitleResult(item["provider"], item["ref"], item["language"], item["release"],
                                     item.get("hi"), item.get("downloads"))
        r.sync = item.get("sync", False)
        r.tier = item.get("tier", 0)  # same order as the list: the "See more" windows show what it does not
        r.com_ref = item.get("com_ref", "")  # the source shown for it in those windows
        results.append(r)
    return results


def _stored():
    try:
        return json.loads(home_window().getProperty(RESULTS_PROPERTY) or "{}")
    except ValueError:
        return {}


def candidates(data):
    """``(targets, originals)``: results in the user's language and in the audio language."""
    target, audio = data.get("target"), data.get("audio")
    results = data.get("results") or []
    targets = [r for r in results if target and languages.same_language(r["language"], target)]
    originals = [r for r in results if audio and languages.same_language(r["language"], audio)]
    return targets[:MAX_EACH], originals[:MAX_EACH]


def missing(target, audio, results, tracks=None):
    """Why no pair can be made from these results ("" when one can): shown on the "without translation"
    lines, which are always listed in bilingual mode. Only the languages of the results are checked:
    the timing is compared when the line is selected (downloads). 0.40.9~beta1: the text tracks of the video
    count too."""
    if not audio:
        return tr(32927)
    if languages.same_language(audio, target):
        return tr(32928, lang_name(target))
    absent = [_code(lang) for lang in (target, audio)
              if not any(languages.same_language(r.language, lang) for r in results) and not own_tracks(tracks, lang)]
    return tr(32929, " / ".join(absent)) if absent else ""


def stored_data():
    """Target, audio language and results of the last search."""
    return _stored()


def same_release(a, b):
    """True when two release names designate the same version (likely the same timing)."""
    return matching.same_release(a, b)


def _order_originals(originals, reference):
    """Same version as the reference first, then sources without a small download quota."""
    def key(item):
        index, r = item
        return (not same_release(r["release"], reference["release"]), r["provider"] in UNLIMITED_FIRST,
                not r.get("sync"), index)

    return [r for _, r in sorted(enumerate(originals), key=key)]


def _label(settings, r):
    if r.get("provider") == "track":  # 0.40.9~beta1: a text track of the video
        return r["release"]
    return "%s · %s" % (settings.provider(r["provider"]).name, r["release"])


def _fetch(settings, r, media):
    path = online.fetch(settings, r["provider"], r["ref"], r["language"], r["release"], media)
    if not path:
        return None, None
    text, _ = formats.decode(read_bytes(path))
    from ..subtitle import parse_srt

    return path, parse_srt(text)


def _shift_text(alignment):
    parts = []
    if abs(alignment.offset) >= 100:
        parts.append(tr(32757, "%+.1f" % (alignment.offset / 1000.0)))
    if abs(alignment.ratio - 1.0) > 1e-4:
        parts.append(tr(32758))
    return (" (%s)" % ", ".join(parts)) if parts else ""


def _build(settings, video, target, reference, ref_path, ref_cues, original, orig_cues, alignment, ref_text=None):
    """Write the bilingual file (and the single-language one); returns the path to load. ``ref_text``: the text of
    the subtitle in your language when it is not the file ``ref_path`` (0.40.9~beta1: put on a track's timing)."""
    from .common import read_text

    from .common import new_output_folder

    if getattr(settings, "remove_sdh", False):  # 0.40.9~beta2 (user request): the pairs are cleaned too
        from .. import sdh
        from ..subtitle import compose_srt

        ref_cues, orig_cues = sdh.clean(ref_cues), sdh.clean(orig_cues)
        ref_text = compose_srt(ref_cues)
    paired = sync.pair(ref_cues, orig_cues, alignment)
    # "Dual EN+FR <release of the reference>": two existing subtitles merged, no translation.
    base = filenames.OutputNames(new_output_folder(), target, original["language"], reference["release"],
                                 merged=True)
    path, _, _ = write_both_outputs(settings, base, paired, ref_text if ref_text is not None else read_text(ref_path))
    remember_output(video, base, target)
    origin = "%s + %s" % (_label(settings, reference), _label(settings, original))
    add_history(video, origin, original["language"], target, [tr(32766)], len(ref_cues))
    notify(tr(32756, _code(target), _code(original["language"]), int(round(alignment.score * 100)))
           + _shift_text(alignment), time_ms=7000, in_box=True)
    log.info("Bilingual without translation: %s + %s, %r", reference["release"], original["release"], alignment)
    return path


def _code(lang):
    return (lang or "?").split("-")[0].upper()


def automatic(settings, target, video, media):
    """Best synchronised pair. Returns ("load", path), ("translate", path, origin) or None."""
    from .. import hearing

    mode = hearing.mode_of(settings)  # 0.40.9~beta2 (user request): hearing impaired last (or first)
    targets, originals = candidates(_stored())
    targets, originals = hearing.order(targets, mode), hearing.order(originals, mode)
    if not targets or not originals:
        notify(tr(32763), time_ms=7000, in_box=True)
        return None
    # 0.40.2~beta2 (user request): the subtitle in your language read before, and the original version its Context
    # Cards were made from, first: the pair is then the same subtitles and gets the same cards
    targets = _preferred_first(targets, CHOSEN_PROPERTY, video)
    reference = targets[0]
    dialog = xbmcgui.DialogProgress()
    dialog.create(ADDON_NAME, tr(32754))
    try:
        ref_path, ref_cues = _fetch(settings, reference, media)
        if not ref_path:
            return None
        best = None
        ordered = _preferred_first(hearing.order(_order_originals(originals, reference), mode), CARDS_VO_PROPERTY,
                                   video)[:MAX_SOURCES]
        for i, original in enumerate(ordered):
            if dialog.iscanceled():
                return None
            dialog.update(int(i * 100 / len(ordered)), tr(32755, _label(settings, original), i + 1, len(ordered)))
            path, cues = _fetch(settings, original, media)
            if not path:
                continue
            alignment = sync.estimate(ref_cues, cues)
            log.info("Pair candidate %s: %r", original["release"], alignment)
            if best is None or alignment.score > best[0].score:
                best = (alignment, original, path, cues)
            if alignment.score >= sync.GOOD:
                break
    finally:
        dialog.close()
    if best is None:
        return None
    alignment, original, path, cues = best
    if alignment.usable:
        return "load", _build(settings, video, target, reference, ref_path, ref_cues, original, cues, alignment)
    notify(tr(32759, int(round(alignment.score * 100))), time_ms=8000, in_box=True)
    return "translate", path, online.origin_label(settings.provider(original["provider"]).name,
                                                   original["release"], original["language"])


class NoOriginal(Exception):
    """No subtitle in the language of the audio synchronised with the one shown (0.39.2~beta3)."""
    code = "no_vo"


def original_cues(settings, video, ref_cues, vo, release="", media=None, should_stop=None):
    """0.39.2~beta3 (user request): Context Cards of a subtitle that is not in the language heard come from the
    original version. Its subtitle is found (a text track of the video, then the online results of the last
    search of this video, same release first, sources with a small download quota last, at most
    ``MAX_SOURCES`` downloads), synchronised on ``ref_cues`` (as for bilingual without translation) and
    returned with the times of ``ref_cues``. Raises ``NoOriginal``."""
    stop = should_stop or (lambda: False)
    best = None

    def consider(cues, label, result=None):
        nonlocal best
        if not cues:
            return False
        alignment = sync.estimate(ref_cues, cues)
        log.info("Context Cards: original version %s: %r", label, alignment)
        if best is None or alignment.score > best[0].score:
            best = (alignment, cues, label, result)
        return alignment.score >= sync.GOOD

    from .. import hearing

    mode = hearing.mode_of(settings)
    data = _stored()
    known = (data.get("results") or []) if data.get("video") == video else []
    for track in hearing.tracks_order(finder.embedded_tracks(video), mode):
        if stop():
            return None
        if track.forced or not track.language or not languages.same_language(track.language, vo):
            continue
        try:  # 0.40.9~beta2 (user request): a stream track's online equivalent first (seconds instead of minutes)
            _, cues = track_cues(settings, video, track, known, media, should_stop=stop)
        except Exception as err:
            log.info("Context Cards: track %s not read (%s)", track.number, err)
            continue
        if cues and consider(cues, "track %s" % track.number):
            break
    if best is None or best[0].score < sync.GOOD:
        data = _stored()
        if data.get("video") == video:
            online_results = [r for r in data.get("results") or [] if languages.same_language(r["language"], vo)]
            for r in hearing.order(_order_originals(online_results, {"release": release or ""}), mode)[:MAX_SOURCES]:
                if stop():
                    return None
                try:
                    _, cues = _fetch(settings, r, media)
                except Exception as err:
                    log.info("Context Cards: %s not downloaded (%s)", r["release"], err)
                    continue
                if consider(cues, "%s %s" % (r["provider"], r["release"]), r):
                    break
    if best is None or not best[0].usable:
        raise NoOriginal(vo)
    alignment, cues, label, result = best
    log.info("Context Cards: made from the original version %s", label)
    if result is not None:  # 0.40.2~beta2: a pair made later prefers it
        remember_choice(CARDS_VO_PROPERTY, video, result)
    return [c for c in sync.pair(ref_cues, cues, alignment) if c.text.strip()]


CHOSEN_PROPERTY = "%s.pair.chosen" % ADDON_ID  # 0.40.2~beta2: the subtitle read as is last, for this video
CARDS_VO_PROPERTY = "%s.pair.cardsvo" % ADDON_ID  # the original version the Context Cards were made from


def remember_choice(name, video, result):
    """``result``: {"provider", "ref"} of an online subtitle (a pair made later prefers it: its cards are reused)."""
    home_window().setProperty(name, json.dumps({"video": video, "provider": result.get("provider"),
                                                "ref": result.get("ref")}))


def _preferred_first(items, name, video):
    try:
        known = json.loads(home_window().getProperty(name) or "{}")
    except ValueError:
        return items
    if known.get("video") != video:
        return items
    same = [r for r in items if r["provider"] == known.get("provider") and str(r["ref"]) == str(known.get("ref"))]
    return same + [r for r in items if r not in same]


def _select(heading, items, settings, reference=None):
    entries = []
    for r in items:
        details = [colored_provider(settings, r["provider"], r.get("com_ref")), lang_name(r["language"])]
        # 0.40.9~beta4 (user request: "same version" means little): no mention; the matching ones come first
        if r.get("hi"):
            details.append("HI")
        item = xbmcgui.ListItem(label=r["release"] or "?", label2=" · ".join(details))
        item.setArt({"icon": "DefaultSubtitles.png"})
        entries.append(item)
    index = xbmcgui.Dialog().select(heading, entries, useDetails=True)
    return items[index] if index >= 0 else None


def colored_provider(settings, provider_id, twin=""):
    from .common import colored, source_name

    return colored(*source_name(settings.provider(provider_id), twin))


def choose(settings, target, video, media):
    """The user picks both subtitles. Returns ("load", path), ("translate", path, origin) or None."""
    data = _stored()
    targets, originals = candidates(data)
    if not targets or not originals:
        notify(tr(32763), time_ms=7000, in_box=True)
        return None
    reference = _select(tr(32752, lang_name(target)), targets, settings)
    if reference is None:
        return None
    original = _select(tr(32753, lang_name(data.get("audio"))), _order_originals(originals, reference),
                       settings, reference)
    if original is None:
        return None
    ref_path, ref_cues = _fetch(settings, reference, media)
    path, cues = _fetch(settings, original, media) if ref_path else (None, None)
    if not path:
        return None
    alignment = sync.estimate(ref_cues, cues)
    if not alignment.usable:
        question = "%s\n%s" % (tr(32760, int(round(alignment.score * 100))), tr(32768))
        translate = xbmcgui.Dialog().yesno(ADDON_NAME, question, nolabel=tr(32762), yeslabel=tr(32761))
        if translate:
            return "translate", path, online.origin_label(settings.provider(original["provider"]).name,
                                                           original["release"], original["language"])
    return "load", _build(settings, video, target, reference, ref_path, ref_cues, original, cues, alignment)


# -- 0.40.9~beta1 (user request): text tracks of the video in the pairs ------------------------------------------
EQUIV_TRIES = 2  # online subtitles tried as an equivalent of a track (download quotas)
EQUIV_MAX_OFFSET_MS = 400  # an equivalent starts its lines at the same moments as the track
PART_SECONDS = 8  # time to read the part of a stream track compared with the online subtitles


def video_track_ref(track):
    """A text track of the video, described like an online result (names of the files, history)."""
    return {"provider": "track", "ref": str(track.number), "language": track.language,
            "release": tr(32965, track.number, lang_name(track.language) if track.language else "?")}


def own_tracks(tracks, language, settings=None):
    """Text tracks of ``language`` (not forced: a forced track only has a few lines); with ``settings``, in the order
    of the hearing-impaired setting (0.40.9~beta2)."""
    found = [t for t in tracks or [] if t.language and languages.same_language(t.language, language) and not t.forced]
    if settings is None:
        return found
    from .. import hearing

    return hearing.tracks_order(found, hearing.mode_of(settings))


def _cues_of(path):
    from ..subtitle import parse_srt

    text, _ = formats.decode(read_bytes(path))
    return parse_srt(text)


def equivalent_online(settings, track, part_cues, results, media, video_name=""):
    """``(path, cues)`` of an online subtitle in the track's language whose lines start at the same moments as
    ``part_cues`` (a part of the track), or ``(None, None)``: downloaded in a second instead of reading the whole
    track of a stream. Same version first, then the sources without a small download quota; ``EQUIV_TRIES``."""
    same = [r for r in results or [] if languages.same_language(r["language"], track.language)]

    def key(item):
        index, r = item
        return (not (r.get("sync") or (video_name and same_release(r["release"], video_name))),
                r["provider"] in UNLIMITED_FIRST, index)

    from .. import hearing

    for r in hearing.order([r for _, r in sorted(enumerate(same), key=key)], hearing.mode_of(settings))[:EQUIV_TRIES]:
        path, cues = _fetch(settings, r, media)
        if not path or not cues:
            continue
        alignment = sync.estimate(part_cues, cues)
        log.info("Equivalent of track %s: %s %r", track.number, r["release"], alignment)
        if alignment.score >= sync.GOOD and abs(alignment.ratio - 1.0) < 1e-3 \
                and abs(alignment.offset) <= EQUIV_MAX_OFFSET_MS:
            return path, cues
    return None, None


def track_cues(settings, video, track, results, media, position_ms=0, should_stop=None):
    """``(path, cues)`` of a whole text track of the video. For a stream, an equivalent online subtitle is looked
    for first (a part of the track is read and compared); else the whole track is read (it can take a while)."""
    import time

    video_name = media.filename if media is not None and getattr(media, "filename", None) else video
    if finder.is_stream(video) and any(languages.same_language(r["language"], track.language) for r in results or []):
        try:
            path, _, _ = finder.extract_embedded(video, track, position_ms, first_part=True, should_stop=should_stop,
                                                 deadline=time.time() + PART_SECONDS)
            part = _cues_of(path) if path else None
        except Exception as err:
            log.info("Track %s: part not read (%s)", track.number, err)
            part = None
        if part:
            found = equivalent_online(settings, track, part, results, media, video_name)
            if found[0]:
                return found
    path, _, _ = finder.extract_embedded(video, track, should_stop=should_stop)
    return (path, _cues_of(path)) if path else (None, None)


def _shifted(cues, alignment):
    from ..subtitle import Cue

    return [Cue(c.index, alignment.apply(c.start), alignment.apply(c.end), c.text) for c in cues]


def pair_with_tracks(settings, video, target, audio, media, tracks, should_stop=None, position_ms=0):
    """Bilingual without translation when the video has a text track in your language and / or in the audio's
    (user request): both tracks (in sync with the video and with each other), or a track and the best online
    subtitle of the other language put on its timing. Returns the path to load, or None."""
    from ..subtitle import compose_srt

    data = _stored()
    results = data.get("results") or []
    from .. import hearing

    mode = hearing.mode_of(settings)
    targets, originals = candidates(dict(data, target=target, audio=audio))
    targets, originals = hearing.order(targets, mode), hearing.order(originals, mode)
    mine, theirs = own_tracks(tracks, target, settings), own_tracks(tracks, audio, settings)
    if not (mine or theirs) or not (mine or targets) or not (theirs or originals):
        return None

    def read(track):
        return track_cues(settings, video, track, results, media, position_ms, should_stop)

    if mine:
        reference = video_track_ref(mine[0])
        ref_path, ref_cues = read(mine[0])
        if not ref_cues:
            return None
        if theirs:
            original = video_track_ref(theirs[0])
            _, orig_cues = read(theirs[0])
            if not orig_cues:
                return None
            return _build(settings, video, target, reference, ref_path, ref_cues, original, orig_cues,
                          sync.Alignment(1.0, 0, 1.0))
        best = None
        for r in hearing.order(_order_originals(originals, reference), mode)[:MAX_SOURCES]:
            if should_stop and should_stop():
                return None
            path, cues = _fetch(settings, r, media)
            if not cues:
                continue
            alignment = sync.estimate(ref_cues, cues)
            log.info("Pair candidate %s on track %s: %r", r["release"], mine[0].number, alignment)
            if best is None or alignment.score > best[0].score:
                best = (alignment, r, cues)
            if alignment.score >= sync.GOOD:
                break
        if best is None or not best[0].usable:
            return None
        return _build(settings, video, target, reference, ref_path, ref_cues, best[1], best[2], best[0])
    # A track in the audio's language only: the best subtitle in your language is put on its timing.
    original = video_track_ref(theirs[0])
    _, orig_cues = read(theirs[0])
    if not orig_cues:
        return None
    best = None
    for r in targets[:MAX_SOURCES]:
        if should_stop and should_stop():
            return None
        path, cues = _fetch(settings, r, media)
        if not cues:
            continue
        alignment = sync.estimate(orig_cues, cues)  # how to put yours on the track's timing
        log.info("Pair candidate %s on track %s: %r", r["release"], theirs[0].number, alignment)
        if best is None or alignment.score > best[0].score:
            best = (alignment, r, path, cues)
        if alignment.score >= sync.GOOD:
            break
    if best is None or not best[0].usable:
        return None
    alignment, reference, ref_path, cues = best
    timed = _shifted(cues, alignment)
    return _build(settings, video, target, reference, ref_path, timed, original, orig_cues,
                  sync.Alignment(1.0, 0, alignment.score), ref_text=compose_srt(timed))


def equivalent_for_track(settings, video, track, media, position_ms=0, should_stop=None):
    """Path of an online subtitle equivalent to a track of a stream (a part of the track read and compared), or
    None (0.40.9~beta1)."""
    import time

    results = _stored().get("results") or []
    if not any(languages.same_language(r["language"], track.language) for r in results):
        return None
    try:
        path, _, _ = finder.extract_embedded(video, track, position_ms, first_part=True, should_stop=should_stop,
                                             deadline=time.time() + PART_SECONDS)
        part = _cues_of(path) if path else None
    except Exception as err:
        log.info("Track %s: part not read (%s)", track.number, err)
        return None
    if not part:
        return None
    video_name = media.filename if media is not None and getattr(media, "filename", None) else video
    return equivalent_online(settings, track, part, results, media, video_name)[0]


def online_pair_possible(target, audio):
    """Both languages are in the online results of the last search."""
    data = _stored()
    results = data.get("results") or []
    return bool(target and audio) and all(any(languages.same_language(r["language"], lang) for r in results)
                                          for lang in (target, audio))
