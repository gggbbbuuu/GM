# -*- coding: utf-8 -*-
"""Entry point called by Kodi's subtitle dialog (xbmc.subtitle.module).

Kodi calls the add-on with ``action=search`` / ``manualsearch`` to list
results, then ``action=download`` for the chosen one; the download action
returns the path of a local subtitle file that Kodi loads and stores.
"""
import logging
import os
import re
import sys
import time

from urllib.parse import parse_qsl, urlencode

import xbmc
import xbmcgui
import xbmcplugin
import xbmcvfs

from .. import encoding, features, filenames, formats, langdetect, languages, matching, pipeline, providers, subtitle
from . import ADDON_ID
from . import engine_health, finder, online, pairing, progress
from .common import (
    remember,
    remembered,
    source_name,
    jsonrpc,
    ADDON_NAME,
    Settings,
    audio_language,
    heard_language,
    kodi_download_languages,
    heard_question_needed,
    HEARD_ASKED_PROPERTY,
    UNKNOWN,
    chosen_heard,
    remember_heard,
    work_language,
    audio_without_language,
    basename,
    dirname,
    ADDON,
    add_history,
    add_usage,
    colored,
    ensure_dir,
    read_text,
    error_message,
    finished_message,
    get_status,
    home_window,
    join,
    lang_name,
    last_output,
    new_output_folder,
    notify,
    notify_service,
    read_bytes,
    service_running,
    setup_logging,
    remember_output,
    tr,
    write_both_outputs,
    write_text,
)
from .progress_dialog import progress_dialog

log = logging.getLogger("subtranslate")

TEMP_DIR = "special://temp/subtranslate/"
SHOWN_PROPERTY = "%s.ResultsGiven" % ADDON_ID  # results given to Kodi's subtitle window (0.33.0)

# Colours of the language indicator, distinct from the source colours (blue, orange, green).
TRANSLATE_COLOR = "FFF48FB1"  # pink: will be translated
MODE_COLOR = "FF80CBC4"  # teal: display mode line
PAIR_COLOR = "FFFFD54F"  # amber: bilingual without translation
LAST_SEARCH_PROPERTY = "%s.lastsearch" % ADDON_ID
SERVICE_TIMEOUT = 15  # seconds to wait for the service to pick up a request


def _plugin_url(**params):
    return "plugin://%s/?%s" % (ADDON_ID, urlencode(params))


def _language_item(target, label2, url, rating="5", sync=False, hearing_impaired=False, label=None):
    lang = languages.get(target)
    item = xbmcgui.ListItem(label=label if label is not None else (lang.kodi_name if lang else target),
                            label2=label2)
    item.setArt({"icon": str(rating), "thumb": (lang.code.split("-")[0] if lang else target)})
    item.setProperty("sync", "true" if sync else "false")
    item.setProperty("hearing_imp", "true" if hearing_impaired else "false")
    return item


def _search_media(params):
    """What to search online: the video playing, or the text typed (manual search)."""
    text = params.get("searchstring")
    if text:
        episode = matching.parse_episode(text)
        title = re.split(r"(?i)\s+(?:s\d{1,2}e\d|\d{1,2}x\d)", text)[0].strip()
        media = (matching.MediaRef(show=title, season=episode[0], episode=episode[1], filename=text) if episode
                 else matching.MediaRef(title=title, filename=text))
        media.typed = True  # not the video playing: no fingerprint
        return media
    return finder.current_media()


def _code(lang):
    return (lang or "?").split("-")[0].upper()


class SearchProgress(object):
    """Progress window shown during the online search; Cancel shows the results found so far."""

    def __init__(self, media):
        self.media = media
        self.dialog = None
        self.cancelled = False

    def start(self, total):
        self.heading = tr(32770, self.media.describe() if self.media is not None else "?")
        self.dialog = progress_dialog()
        self.dialog.create(ADDON_NAME, self.heading)

    def update(self, statuses, total):
        if self.dialog is None:
            return
        sources = ["%s %s" % (colored(s.provider.name, s.provider.color), online.status_text(s, short=True))
                   for s in statuses]
        per_line = 2 if self.dialog.tall else len(sources) or 1  # 2026-12-10: the add-on's window: two per line
        done = "\n".join(" · ".join(sources[i:i + per_line]) for i in range(0, len(sources), per_line))
        lines = [self.heading, done or "..."]
        lines.append(tr(32772))
        self.dialog.update(int(len(statuses) * 100 / total) if total else 100, "\n".join(lines))

    def stopped(self):
        if self.dialog is not None and self.dialog.iscanceled():
            self.cancelled = True
        return self.cancelled

    def close(self):
        if self.dialog is not None:
            self.dialog.close()


def _embedded_async(video):
    """List the text subtitle tracks of the video while the online search runs (index only)."""
    import threading

    box = {}

    def probe():
        try:
            box["tracks"] = finder.embedded_tracks(video)
        except Exception as err:  # never break the list for this
            log.debug("Cannot read the embedded subtitles: %s", err)

    thread = threading.Thread(target=probe)
    thread.daemon = True
    thread.start()
    return thread, box


EMBEDDED_WAIT = 3  # seconds the list waits for the tracks of the video after the online search
EMBEDDED_DEADLINE = 20  # seconds an extraction may take (streaming: one request per subtitle line)
QUICK_TRACK_SECONDS = 5  # 0.40.8~beta4 (user request): a stream track read as is in this time is given as a file


def video_tracks(tracks, target):
    """Text tracks of the video worth listing: not those already in the target language (Kodi shows them)."""
    return [t for t in tracks or [] if not (t.language and languages.same_language(t.language, target))]


def vo_tracks(tracks, target, vo):
    """Tracks for "In the original version": in the language of the audio, never forced ones (0.39.0~beta1, user
    report: a forced track only has a few lines)."""
    return [t for t in video_tracks(tracks, target)
            if vo and t.language and languages.same_language(t.language, vo) and not t.forced]


def _track_details(track):
    details = [lang_name(track.language) if track.language else tr(32966)]
    if track.name and track.name.strip().lower() != details[0].lower():  # not "English · English"
        details.append(track.name)
    if track.forced:
        details.append(tr(32962))
    return " · ".join(details)


def _translate_track_item(handle, target, track):
    url = _plugin_url(action="download", embedded=str(track.number), target=target)
    text = "%s %s · %s" % (colored("[%s]" % tr(33425, track.number), TRANSLATE_COLOR),
                           colored("%s > %s" % (_code(track.language), _code(target)), TRANSLATE_COLOR),
                           _track_details(track))
    xbmcplugin.addDirectoryItem(handle, url, _language_item(target, text, url, "5"), isFolder=False)


def _vo_track_item(handle, target, track):
    """Read as it is: Kodi shows its own track, the service makes the cards (0.37.0~beta19)."""
    url = _plugin_url(action="download", embedded=str(track.number), asis="1", lang=track.language, target=target)
    text = "[%s] %s · %s" % (tr(33425, track.number), _code(track.language), _track_details(track))
    xbmcplugin.addDirectoryItem(handle, url, _language_item(track.language, text, url, "5"), isFolder=False)


def _playback_ms():
    try:
        return int(xbmc.Player().getTime() * 1000)
    except Exception:
        return 0


def _extract_embedded(number, video, whole=False, seconds=None, quiet=False):
    """Extract the embedded track ``number`` of the video (progress window, Cancel).

    Returns ``(path, origin, rest)``: for a stream translated by the service, only the lines around the
    playback position are read here (a few seconds) and ``rest`` asks the service to read the whole
    track in the background; ``(None, None, None)`` on failure. 0.40.8~beta4: ``seconds`` limits the time, ``quiet``
    says nothing on failure (another way follows).
    """
    from .. import embedded

    tracks = [t for t in finder.embedded_tracks(video) if str(t.number) == str(number)]
    if not tracks:
        notify(tr(32964), error=True, time_ms=7000, in_box=True)
        return None, None, None
    track = tracks[0]
    dialog = xbmcgui.DialogProgress()
    dialog.create(ADDON_NAME, tr(32963))
    try:
        path, rest, _ = finder.extract_embedded(video, track, _playback_ms(),
                                                first_part=service_running() and not whole,
                                                should_stop=dialog.iscanceled,
                                                deadline=time.time() + (seconds or EMBEDDED_DEADLINE))
    except embedded.NotQuick as err:
        log.info("Embedded track %s of %s: %s", number, video, err)
        if str(err) != "stopped" and not quiet:
            notify(tr(32964), error=True, time_ms=7000, in_box=True)
        return None, None, None
    except Exception as err:
        log.error("Embedded subtitle track %s of %s: %s", number, video, err)
        if not quiet:
            notify(tr(32964), error=True, time_ms=7000, in_box=True)
        return None, None, None
    finally:
        dialog.close()
    if not path:
        if not quiet:
            notify(tr(32964), error=True, time_ms=7000, in_box=True)
        return None, None, None
    return path, embedded_origin(track), rest


def kodi_track_index(video, track, tracks=None, streams=None):
    """Index in Kodi's subtitle list of the text track ``track`` of the video (the n-th internal stream of its
    language), or None. ``streams``: Kodi's list (``Player.GetProperties`` "subtitles")."""
    if streams is None:
        players = jsonrpc("Player.GetActivePlayers") or []
        player = next((p.get("playerid") for p in players if p.get("type") == "video"), None)
        if player is None:
            return None
        streams = (jsonrpc("Player.GetProperties", playerid=player, properties=["subtitles"]) or {}).get(
            "subtitles") or []
    tracks = tracks if tracks is not None else finder.embedded_tracks(video)
    external = (xbmc.getLocalizedString(21602) or "(External)", "(External)")
    language = track.language or ""
    internal = [s for s in streams if not s.get("isexternal") and s.get("name") not in external and
                not str(s.get("name") or "").endswith(external) and
                (languages.normalize(s.get("language") or "") or "") == language]
    mine = [t for t in tracks if (t.language or "") == language]
    rank = next((i for i, t in enumerate(mine) if str(t.number) == str(track.number)), None)
    if rank is None or len(internal) != len(mine):  # not the same tracks: the rank could point at another one
        return None
    return internal[rank].get("index")


def without_sdh(settings, path):
    """0.40.9~beta2 (user request): with "Remove hearing-impaired notes", a subtitle shown as is is a cleaned copy
    (only an SRT file; the original stays as it is). Returns the path to load."""
    if not path or not getattr(settings, "remove_sdh", False) or not path.lower().endswith(".srt"):
        return path
    try:
        from .. import sdh, subtitle

        text, _ = encoding.decode(read_bytes(path))
        cues = subtitle.parse_srt(text)
        cleaned = sdh.clean(cues)
        if not cleaned or [c.text for c in cleaned] == [c.text for c in cues]:
            return path
        folder = TEMP_DIR + "clean/"
        ensure_dir(folder)
        out = folder + basename(path)
        write_text(out, subtitle.compose_srt(cleaned))
        log.info("Hearing-impaired notes removed: %d line(s) changed", sum(
            1 for a, b in zip(cues, cleaned) if a.text != b.text) + len(cues) - len(cleaned))
        return out
    except Exception as err:
        log.info("Hearing-impaired notes not removed (%s)", err)
        return path


def _equivalent_of_track(settings, number, video):
    """0.40.9~beta1: path of an online subtitle equivalent to track ``number`` of a stream, or None."""
    try:
        track = next((t for t in finder.embedded_tracks(video) if str(t.number) == str(number)), None)
        if track is None:
            return None
        dialog = xbmcgui.DialogProgress()
        dialog.create(ADDON_NAME, tr(32963))
        try:
            return pairing.equivalent_for_track(settings, video, track, finder.current_media(), _playback_ms(),
                                                should_stop=dialog.iscanceled)
        finally:
            dialog.close()
    except Exception as err:
        log.info("Track %s: no equivalent looked for (%s)", number, err)
        return None


def _pair_with_tracks(settings, video, target, audio, params):
    """0.40.9~beta1 (user request): bilingual without translation from the text tracks of the video (both, or one
    and the other language online). A video on the device: made now, ``("load", path)``. A stream (reading a
    whole track takes a while): Kodi shows the track in your language at once, the service makes the pair in the
    background and loads it when ready; None."""
    tracks = finder.embedded_tracks(video)
    if finder.is_browsable(video):
        dialog = xbmcgui.DialogProgress()
        dialog.create(ADDON_NAME, tr(32754))
        try:
            path = pairing.pair_with_tracks(settings, video, target, audio, finder.current_media(), tracks,
                                            should_stop=dialog.iscanceled)
        finally:
            dialog.close()
        if not path:
            notify(tr(33513), time_ms=7000, in_box=True)
            return None
        return "load", path
    mine = pairing.own_tracks(tracks, target, settings)
    if mine:
        _show_video_track(mine[0].number, video)
    if service_running():
        notify_service("pair_tracks", {"video": video, "target": target, "audio": audio or ""})
    _usage(video, a="pair", lang="%s-%s" % (audio or "", target), qs=params.get("qs"))
    xbmc.executebuiltin("Dialog.Close(all,true)")
    notify(tr(33512, _code(target), _code(audio)), time_ms=5000, in_box=True)
    return None


def _show_video_track(number, video):
    """Show track ``number`` of the video with Kodi's player; True when done."""
    try:
        tracks = finder.embedded_tracks(video)
        track = next((t for t in tracks if str(t.number) == str(number)), None)
        index = kodi_track_index(video, track, tracks) if track is not None else None
        if index is None:
            return False
        player = xbmc.Player()
        player.setSubtitleStream(index)
        player.showSubtitles(True)
        log.info("Track %s of the video shown by Kodi (stream %s), read as is", number, index)
        return True
    except Exception as err:
        log.info("Track %s of the video not shown by Kodi (%s)", number, err)
        return False


def embedded_origin(track):
    return tr(32965, track.number, lang_name(track.language) if track.language else tr(32966))


def _count_local_async(settings):
    """Count the files of the folders while the online search runs."""
    import threading

    box = {}

    def count():
        try:
            box["count"] = finder.count_local(settings.include_other_addons)
        except Exception as err:  # never break the list for this
            log.debug("Cannot count local files: %s", err)
            box["count"] = 0

    thread = threading.Thread(target=count)
    thread.daemon = True
    thread.start()
    return thread, box


def search(handle, params, settings):
    """Main list: search info line, online results, folders, browse. Nothing is chosen automatically."""
    target = settings.resolve_target(params.get("preferredlanguage"))
    target_name = lang_name(target)
    _HEARD.clear()
    _ask_heard_if_needed(settings, target)  # 0.39.2~beta5: before the search (the audio language decides it)
    audio = audio_language(target)
    counting, local_box = _count_local_async(settings)
    probing, embedded_box = _embedded_async(finder.playing_video())
    media = _search_media(params)
    outcome = online.search(settings, media, target, audio, progress=SearchProgress(media))
    probing.join(EMBEDDED_WAIT)
    all_tracks = embedded_box.get("tracks") or []
    # Why no "without translation" pair can be made ("" when one can): those lines are then hidden and
    # the reason goes to the details of the search line. 0.40.9~beta1: the tracks of the video count too.
    why = pairing.missing(target, audio, outcome.all_results, all_tracks) if settings.bilingual else ""
    details = online.details_text(outcome)
    if why:
        details += "\n\n" + tr(32931, why)
    home_window().setProperty(LAST_SEARCH_PROPERTY, details)
    pairing.remember_results(outcome, target, audio)

    # Quick select (with the bilingual lines), in your languages (as is), to translate; the tracks of the video go
    # in the section of their action. No section "In the original version" (user decision): a language you read is
    # in "In your languages" also when it is the audio's.
    from . import context_cards

    direct, _, others, vo = _split(settings, outcome.all_results, target, audio)
    tracks = video_tracks(all_tracks, target)
    _quick_select(handle, settings, outcome, target, audio, why, media, all_tracks)
    # 0.40.8~beta3 (user request): the video's own tracks in your language, first (read as is, with the cards); then
    # those of the original version when you read it too
    as_is = [target] + [l for l in online.target_languages(settings, target)
                        if vo and languages.same_language(l, vo)]
    own_tracks = [t for lang in as_is for t in all_tracks
                  if t.language and languages.same_language(t.language, lang) and not t.forced]
    if direct or own_tracks:
        names = ", ".join(lang_name(l).upper() for l in online.target_languages(settings, target)
                          if any(languages.same_language(r.language, l) for r in direct)
                          or any(languages.same_language(t.language, l) for t in own_tracks))
        title = tr(32791, names, len(direct) + len(own_tracks))
        if vo and context_cards.enabled(settings) and settings.cards_as_is:  # 0.39.2~beta3: cards from the VO
            if cards_follow(settings, target):  # beta4: not while a dub in your language is heard
                title += CARDS_MARK
        if own_tracks:
            _header(handle, target, title)
            for track in own_tracks:
                _vo_track_item(handle, target, track)
            _section(handle, settings, target, None, direct, "direct")
        else:
            _section(handle, settings, target, title, direct, "direct")
    title = tr(32793, target_name.upper(), len(others) + len(tracks))
    if cards_follow(settings, target):
        title += CARDS_MARK
    if others or tracks:
        _header(handle, target, title)
        for track in tracks:
            _translate_track_item(handle, target, track)
        _section(handle, settings, target, None, others, "translate")
    elif outcome.statuses:
        # No subtitle to translate in the languages searched: offer a wider search (longer).
        _header(handle, target, tr(32793, target_name.upper(), 0))
        url = _plugin_url(action="download", wide="1", target=target)
        xbmcplugin.addDirectoryItem(handle, url, _language_item(target, tr(32950), url, "0"), isFolder=False)

    # On this device: files found in folders (counted while searching online), any file.
    counting.join(5)
    local = local_box.get("count", 0)
    _header(handle, target, tr(32794))
    if local:
        url = _plugin_url(action="download", local="1", target=target)
        xbmcplugin.addDirectoryItem(handle, url, _language_item(target, tr(32504, local), url, "0"),
                                    isFolder=False)
    url = _plugin_url(action="download", browse="1", target=target)
    xbmcplugin.addDirectoryItem(handle, url, _language_item(target, tr(32505), url, "0"), isFolder=False)

    # Options (0.39.0~beta1): display mode and Context Cards switched here; the rare lines in "More options".
    _header(handle, target, tr(32795))
    current, other = (tr(32652), tr(32651)) if settings.bilingual else (tr(32651), tr(32652))
    url = _plugin_url(action="download", toggle="1", target=target)
    xbmcplugin.addDirectoryItem(handle, url, _language_item(
        target, colored(tr(32650, current, other), MODE_COLOR), url, "0"), isFolder=False)
    if features.CONTEXT_CARDS:
        url = _plugin_url(action="download", cards_toggle="1", target=target)
        text = tr(33424) if context_cards.enabled(settings) else tr(33423)
        xbmcplugin.addDirectoryItem(handle, url, _language_item(target, colored(text, MODE_COLOR), url, "0"),
                                    isFolder=False)
    _set_aside_lines(handle, settings, target, outcome)
    if finder.playing_video() and service_running():  # 0.39.2~beta11 (user request): in the options directly
        url = _plugin_url(action="download", ear_sync="1", target=target)  # beta15: the 2nd point is asked after
        xbmcplugin.addDirectoryItem(handle, url, _language_item(target, tr(33448), url, "0", label=""),
                                    isFolder=False)
    url = _plugin_url(action="download", options="1", target=target, cached="1" if outcome.cached_at else "",
                      age=str(int((time.time() - outcome.cached_at) // 60)) if outcome.cached_at else "")
    xbmcplugin.addDirectoryItem(handle, url, _language_item(target, tr(33426), url, "0", label=""),
                                isFolder=False)

    # Results line (user choice, 0.20.0; before the settings since 0.33.0): what was searched and the
    # answer of each source (select: details).
    info = tr(32500, outcome.describe_media())
    summary = outcome.summary()
    if summary:
        info += " - " + summary
    if not outcome.results:
        info += " - " + (tr(outcome.reason) if outcome.reason else tr(32506))
    if getattr(outcome, "os_limit", None) is not None:
        info += " - " + tr(33229, online.reset_text(outcome.os_limit))
    if any(r.provider == "opensubtitles" for r in outcome.results):
        info += " - " + tr(33230)  # credit asked by OpenSubtitles (free key, terms for integrators)
    url = _plugin_url(action="download", info="1", target=target)
    xbmcplugin.addDirectoryItem(handle, url, _language_item(target, info, url, "0", label=""), isFolder=False)

    # SubTranslate settings: always the last line of the list (user choice, 0.33.0).
    url = _plugin_url(action="download", settings="1", target=target)
    xbmcplugin.addDirectoryItem(handle, url, _language_item(target, tr(32797), url, "0", label=""),
                                isFolder=False)

    message = outcome.no_result_message()
    if message:
        notify(message, time_ms=8000)
    elif outcome.missing:
        _keys_tip_once(outcome.missing)
    log.info("Search for %s: %d online result(s), %d local file(s); target %s",
             outcome.describe_media(), len(outcome.all_results), local, target_name)


TIP_SHOWN = "keys_tip_shown"  # setting: the tip about API keys is shown once


def _keys_tip_once(missing):
    """First use without the optional keys: one notification suggesting them."""
    if remembered(TIP_SHOWN):
        return
    notify(tr(32841, ", ".join(p.name for p in missing)), time_ms=10000)
    remember(TIP_SHOWN)


def _help(settings, target):
    """Short guide: what the result sections mean, the main settings, the API keys worth adding."""
    key_help = {"subdl": 32418, "subsource": 32726}
    missing = [p.id for p in settings.missing_keys()]
    lines = [tr(32882, lang_name(target)), "", "[B]%s[/B]" % tr(32883), tr(32884), "",
             "[B]%s[/B]" % tr(32885), tr(32886, settings.engine_chain()[0].name), "",
             "[B]%s[/B]" % tr(32887), tr(32888)]
    for provider_id, name in (("subdl", "SubDL"), ("subsource", "SubSource")):
        state = tr(32890) if provider_id in missing else tr(32891)
        lines.append("- %s (%s): %s" % (name, state, tr(key_help[provider_id])))
    lines += ["", tr(32889)]
    xbmcgui.Dialog().textviewer(tr(32881), "\n".join(lines))
    if xbmcgui.Dialog().yesno(ADDON_NAME, tr(32839)):
        ADDON.openSettings()
        online.clear_cache()


SECTION_SIZE = 10  # results shown per section; the others in a selection window
HEADER_COLOR = "FFB0BEC5"  # light grey: section titles


def _header(handle, target, text):
    """Section title: bold, no flag nor stars; selecting it does nothing."""
    url = _plugin_url(action="download", noop="1")
    item = xbmcgui.ListItem(label="", label2="[B]%s[/B]" % colored(text, HEADER_COLOR))
    item.setArt({"icon": "0", "thumb": ""})
    item.setProperty("sync", "false")
    item.setProperty("hearing_imp", "false")
    xbmcplugin.addDirectoryItem(handle, url, item, isFolder=False)


# 0.40.8~beta2 (user request: lines of more than two lines in Estuary): short source names in the list (the
# whole name in the selection window of all the results); the help page gives the legend.
SHORT_SOURCES = {"opensubtitles": "OS", "opensubtitles_org": "OS.org", "subsource": "SubSrc", "gestdown": "A7",
                 "bsplayer": "BSP"}


def _short_count(count):
    """2033 -> "2k", 36 -> "36"."""
    return "%dk" % int(round(count / 1000.0)) if count >= 1000 else str(count)


def _result_label(settings, r, target, direct, short=True):
    """``[Source] release · N downloads`` (``[Source] EN > FR · release`` when it will be translated); ``short``:
    the short source name and "2k dl" (0.40.8~beta2), the release name is always whole."""
    provider = settings.provider(r.provider)
    twin = getattr(r, "com_ref", "")
    name, color = source_name(provider, twin)
    if short and not twin:  # a subtitle of both sites: ``TWIN_SOURCE``
        name = SHORT_SOURCES.get(r.provider, name)
    parts = [colored("[%s]" % name, color)]
    if not direct:
        parts.append(colored("%s > %s" % (_code(r.language), _code(target)), TRANSLATE_COLOR))
    label2 = "%s · %s" % (" ".join(parts), r.release)
    if r.downloads:
        label2 += " · " + (tr(33510, _short_count(r.downloads)) if short else tr(32544, r.downloads))
    return label2


def _result_url(r, target, direct, vo=False, qs=""):
    extra = {"qs": qs} if qs else {}  # 0.40.8~beta1: the line of "Quick select"
    return _plugin_url(action="download", provider=r.provider, ref=r.ref, lang=r.language, name=r.release,
                       target=target, direct="1" if direct else "", vo="1" if vo else "", **extra)


def _result_item(handle, settings, r, target, direct, vo=False):
    url = _result_url(r, target, direct, vo)
    # Kodi names and flags the loaded file from the label: the subtitle's own language when loaded as is.
    xbmcplugin.addDirectoryItem(handle, url, _language_item(
        r.language if direct else target, _result_label(settings, r, target, direct), url, providers.stars(r),
        r.sync, r.hearing_impaired), isFolder=False)


def _sections(settings, results, target, audio, reads=None):
    """``(direct, to_translate)``: subtitles in a language read without translation (preferred language
    first, then Kodi's list), and those to translate: other languages, plus the read languages that are
    also source languages (the audio language: the language of the dialogues)."""
    reads = reads if reads is not None else online.target_languages(settings, target)
    sources = online.source_languages(settings, target, audio)

    def among(lang, langs):
        return any(languages.same_language(lang, l) for l in langs)

    def read_rank(r):
        return next((i for i, l in enumerate(reads) if languages.same_language(r.language, l)), len(reads))

    # Right title first (``tier``, set by the ranking), then the order of the languages; stable: the rest of the
    # ranking is kept. A film of another title in the preferred language does not come before the right one.
    direct = sorted([r for r in results if among(r.language, reads)],
                    key=lambda r: (getattr(r, "tier", 0), read_rank(r)))
    others = [r for r in results if not languages.same_language(r.language, target)
              and (not among(r.language, reads) or among(r.language, sources))]
    return direct, others


def _quick_source(settings, r):
    """Source named in the lines of "Quick select" (``TWIN_SOURCE`` in its colour for a subtitle of both sites)."""
    provider = settings.provider(r.provider)
    twin = getattr(r, "com_ref", "")
    return colored(*source_name(provider, twin)) if twin else provider.name


def _best_match(settings, outcome, target, audio, media, tracks):
    """0.40.8~beta1 (user request): ``(qs, url, text, language, result, alternative)`` of the best match, or None.
    Order: a subtitle in your language made for the video (as is), your language's track of the video (as is),
    0.40.9~beta5 (user request: your language before a translation, the "same version" test can miss a subtitle in
    sync) the best subtitle in your language, then a track to translate, the best subtitle made for the video to
    translate. ``alternative`` (``(url, text)`` or None): with a subtitle in your language not known to be made for
    the video, the translation offered too."""
    from .. import hearing

    mode = hearing.mode_of(settings)  # 0.40.9~beta2 (user request): hearing impaired last (or first)
    results = online.right_title(outcome.all_results)  # never another film because it is in your language
    same = hearing.order([r for r in results if online.suitable(r, media)], mode)
    tracks = hearing.tracks_order(tracks, mode)
    mine = [r for r in same if languages.same_language(r.language, target)]
    if mine:
        r = mine[0]
        return ("best", _result_url(r, target, True, qs="best"),
                tr(33501, _code(r.language), _quick_source(settings, r)), r.language, r, None)
    own = [t for t in tracks if t.language and languages.same_language(t.language, target) and not t.forced]
    if own:
        url = _plugin_url(action="download", embedded=str(own[0].number), asis="1", lang=own[0].language,
                          target=target, qs="track")
        return "track", url, tr(33504, _code(target)), target, None, None

    def translation(qs, alternative=False):
        others = [t for t in video_tracks(tracks, target) if not t.forced]
        if others:
            sources = online.source_languages(settings, target, audio)

            def rank(track):
                return next((i for i, l in enumerate(sources)
                             if track.language and languages.same_language(l, track.language)), len(sources))
            track = hearing.tracks_order(sorted(others, key=rank), mode)[0]
            url = _plugin_url(action="download", embedded=str(track.number), target=target, qs=qs)
            return url, tr(33522 if alternative else 33503, _code(track.language), _code(target)), None
        translate = [r for r in same if not languages.same_language(r.language, target)]
        if translate:
            r = translate[0]
            return (_result_url(r, target, False, qs=qs),
                    tr(33521 if alternative else 33502, _code(r.language), _code(target),
                       _quick_source(settings, r)), r)
        return None

    yours = hearing.order([r for r in results if languages.same_language(r.language, target)], mode)
    if yours:
        r = yours[0]
        alternative = translation("alt", alternative=True)
        return ("best", _result_url(r, target, True, qs="best"),
                tr(33501, _code(r.language), _quick_source(settings, r)), r.language, r,
                alternative[:2] if alternative else None)
    found = translation("best")
    if found:
        url, text, r = found
        return "best", url, text, target, r, None
    return None


def _quick_select(handle, settings, outcome, target, audio, why, media, tracks):
    """"Quick select" (0.40.8~beta1, user request), at the top: the best match, the video's own track in your
    language, and in bilingual mode the bilingual lines (the "Bilingual" section is gone; "choose both subtitles"
    is in "More options...")."""
    from .. import hearing

    lines = []
    best = _best_match(settings, outcome, target, audio, media, tracks)
    tracks = hearing.tracks_order(tracks, hearing.mode_of(settings))
    if best:
        qs, url, text, lang, r, alternative = best
        lines.append((url, "[B]%s[/B]" % text, lang, r))
        if alternative:  # 0.40.9~beta5: the translation too, when yours is not known to be made for the video
            lines.append((alternative[0], alternative[1], target, None))
    own = [t for t in tracks if t.language and languages.same_language(t.language, target) and not t.forced]
    online_mine = bool(best and best[4] is not None and languages.same_language(best[4].language, target))
    # 0.40.8~beta4 (user request): not offered when a subtitle in your language of the same version is online (quick)
    if own and not online_mine and not (best and best[0] == "track"):
        url = _plugin_url(action="download", embedded=str(own[0].number), asis="1", lang=own[0].language,
                          target=target, qs="track")
        lines.append((url, tr(33505, _code(target)), target, None))
    if settings.bilingual:
        if not why:
            url = _plugin_url(action="download", target=target, pair="auto", qs="pair")
            lines.append((url, colored(tr(33506, _code(target), _code(audio)), PAIR_COLOR), target, None))
        source = _best_to_translate(outcome.all_results, target, audio, settings)
        url = _plugin_url(action="download", target=target, bilingual_translate="1", qs="bitrans")
        text = tr(33507, _code(source.language if source else audio), _code(target))
        lines.append((url, colored(text, PAIR_COLOR), target, None))
        if why:  # selecting it shows the details of the search
            url = _plugin_url(action="download", info="1", target=target)
            lines.append((url, tr(33508, why), target, None))
    if not lines:
        return
    _header(handle, target, tr(33500) + (CARDS_MARK if cards_follow(settings, target) else ""))
    for url, text, lang, r in lines:
        xbmcplugin.addDirectoryItem(handle, url, _language_item(
            lang, text, url, providers.stars(r) if r else "5", bool(r and r.sync),
            bool(r and r.hearing_impaired)), isFolder=False)


def _best_to_translate(results, target, audio, settings=None):
    """Best result to translate for "bilingual with translation": in the audio language if any (the
    original then matches what is heard), otherwise the best ranked one in another language. 0.40.9~beta2: the
    hearing-impaired setting."""
    from .. import hearing

    others = hearing.order(online.right_title([r for r in results if not languages.same_language(r.language, target)]),
                           hearing.mode_of(settings))
    in_audio = [r for r in others if audio and languages.same_language(r.language, audio)]
    return (in_audio or others or [None])[0]


def _pick(rows, heading, settings, target, direct):
    """Selection window over ``rows``; download params of the chosen one, or None."""
    items = []
    for r in rows:
        label = r.release or "?"
        flag = _flag(r.language)
        if not flag:  # no flag image found: the language is written
            label = "%s · %s" % (lang_name(r.language), label)
        item = xbmcgui.ListItem(label=label, label2=_result_label(settings, r, target, direct, short=False))
        item.setArt({"icon": flag or "DefaultSubtitles.png"})
        items.append(item)
    index = xbmcgui.Dialog().select(heading, items, useDetails=True)
    if index < 0:
        return None
    r = rows[index]
    return {"provider": r.provider, "ref": r.ref, "lang": r.language, "name": r.release,
            "direct": "1" if direct else ""}


def _section(handle, settings, target, title, results, kind):
    """A section of online results (``title``: its header, None when already written), with "Other
    results..." beyond ``SECTION_SIZE``."""
    if title:
        _header(handle, target, title)
    for r in results[:SECTION_SIZE]:
        _result_item(handle, settings, r, target, kind in ("direct", "vo"), vo=kind == "vo")
    rest = results[SECTION_SIZE:]
    if not rest:
        return
    # Kodi names and flags the file it loads from the line selected in its window, not from the choice made
    # in the selection window: subtitles loaded as is get one line for each of their languages. Those to
    # translate end up in the target language: one line, with its flag.
    if kind in ("direct", "vo"):
        groups = _by_language(rest)
    else:
        groups = [("", rest)]
    for lang, rows in groups:
        extra = {"more_lang": lang} if lang else {}
        url = _plugin_url(action="download", more=kind, target=target, **extra)
        xbmcplugin.addDirectoryItem(handle, url, _language_item(
            lang or target, tr(32796, len(rows)), url, "0"), isFolder=False)


def _language_key(result):
    return languages.normalize(result.language) or result.language


def _by_language(results):
    """``[(language, results)]``, languages in the order they first appear, results in their order."""
    groups = {}
    for r in results:
        groups.setdefault(_language_key(r), []).append(r)
    return list(groups.items())


# Kodi's subtitle window gets only the language code of a result (``thumb``): the skin draws the flag from its
# own images. The selection window shows the image it is given, so the same ones are looked for in the skin in
# use: Estuary, then Confluence and the skins made from it.
SKIN_FLAGS = ("windows/subtitles/flags/%s.png", "Subtitles/flags/%s.png")
FLAGS_ADDON = "resource.images.languageflags.colour"  # for the other skins, only when it happens to be installed


def _flag(code):
    """Image of the flag of a language: the skin's, else the flag add-on's; None when there is none."""
    code = languages.normalize(code) or code or ""
    base = code.split("-")[0].lower()
    names = ["pb", base] if code == "pt-BR" else [base]  # "pb": Kodi's name of the Brazilian flag
    for pattern in SKIN_FLAGS:
        for name in names:
            if xbmc.skinHasImage(pattern % name):
                return pattern % name
    if xbmc.getCondVisibility("System.HasAddon(%s)" % FLAGS_ADDON):
        return "resource://%s/%s.png" % (FLAGS_ADDON, names[0])
    return None


def original_language(audio, target):
    """The language of the section "In the original version" (0.39.0~beta1): the audio's, unless it is the
    target (a film already in your language), else None."""
    return audio if audio and not languages.same_language(audio, target) else None


def _split(settings, results, target, audio):
    """``(direct, vo, to_translate, vo_language)``. The section "In the original version" (0.39.0~beta1) is not
    shown (user decision): ``vo`` stays empty and the audio's language stays in "In your languages" if you read it."""
    direct, others = _sections(settings, results, target, audio)
    return direct, [], others, original_language(audio, target)


# A yellow star in the headers of the sections whose subtitles get Context Cards: "*" because the GUI fonts
# have no black star character (the black star U+2605 shows as a box in Estuary, checked in Kodi 20).
CARDS_MARK = " [COLOR FFFFCC33]*[/COLOR]"  # the header is bold already (no nested [B]: shown as text)


_HEARD = {}  # the language heard, asked once for each list


def _heard():
    if "code" not in _HEARD:
        _HEARD["code"] = heard_language()
    return _HEARD["code"]


def cards_follow(settings, target):
    """Context Cards will be made for what is heard (0.39.2~beta5): on, and the audio is not in the language of
    the explanations (unless they are wanted for it too). The yellow stars of the results follow it."""
    from . import context_cards

    if not context_cards.enabled(settings):
        return False
    heard = _heard()
    return not (heard and languages.same_language(heard, context_cards.explain_language(settings, target))
                and not settings.cards_same_language)


def _vo_title(settings, vo, count, target):
    if cards_follow(settings, target):
        return tr(33422, lang_name(vo).upper(), count) + CARDS_MARK
    return tr(33421, lang_name(vo).upper(), count)


def _ask_heard_if_needed(settings, target):
    from . import context_cards

    video = finder.playing_video()
    if context_cards.enabled(settings) and video and heard_question_needed(video):
        home_window().setProperty(HEARD_ASKED_PROPERTY + video, "1")  # Back: not asked again in this session
        ask_heard(settings, target, video)


def ask_heard(settings, target, video):
    """"Which language do you hear?" (0.39.2~beta5, user request): the track played has no language. The work's
    original language first, then yours, Kodi's subtitle languages, English, the others, "I don't know".
    Remembered for this video. Returns the code, ``UNKNOWN`` or None (closed)."""
    work = work_language()
    entries, seen = [], set()
    if work:
        entries.append((work, tr(33433, lang_name(work))))
        seen.add(work)
    for code in [target] + kodi_download_languages() + ["en"]:
        code = languages.normalize(code) if code else None
        if code and code not in seen:
            seen.add(code)
            entries.append((code, lang_name(code)))
    entries += [("other", tr(33434)), (UNKNOWN, tr(33435))]
    index = xbmcgui.Dialog().select(tr(33432), [label for _, label in entries])
    if index < 0:
        return None
    code = entries[index][0]
    if code == "other":
        others = sorted((c for c in languages.codes() if c not in seen), key=lang_name)
        chosen = xbmcgui.Dialog().select(tr(33432), [lang_name(c) for c in others])
        if chosen < 0:
            return None
        code = others[chosen]
    remember_heard(video, code)
    _HEARD.clear()
    return code


def _more(kind, target, settings, only=None):
    """The results not shown in a section (``only``: those of one language), in a selection window. Returns
    download params or None."""
    direct, vo_rows, others, vo = _split(settings, pairing.stored_results(), target,
                                         pairing.stored_data().get("audio"))
    rows = {"direct": direct, "vo": vo_rows}.get(kind, others)[SECTION_SIZE:]
    if only:
        rows = [r for r in rows if _language_key(r) == only]
    if not rows:
        return None
    if kind == "direct":
        names = ", ".join(sorted({lang_name(r.language).upper() for r in rows}))
        title = tr(32791, names, len(rows))
    elif kind == "vo":
        title = _vo_title(settings, vo, len(rows), target)
    else:
        title = tr(32793, lang_name(target).upper(), len(rows))
    chosen = _pick(rows, tr(32798, title), settings, target, kind in ("direct", "vo"))
    if chosen and kind == "vo":
        chosen["vo"] = "1"
    return chosen


def _wide(target, settings):
    """"Search other languages": a longer search in common subtitle languages, then a selection window
    of the subtitles found. Returns download params (to translate) or None."""
    stored = pairing.stored_data()
    langs = [target] + online.wide_languages(stored.get("langs") or [target])
    media = finder.current_media()
    outcome = online.search(settings, media, target, stored.get("audio"), progress=SearchProgress(media),
                            langs=langs)
    rows = [r for r in outcome.all_results if not languages.same_language(r.language, target)]
    if not rows:
        notify(tr(32952), time_ms=7000)
        return None
    return _pick(rows, tr(32951, len(rows)), settings, target, False)


def _toggle_bilingual(handle, settings, video):
    """Switch single-language <-> bilingual; reload the current translation in the new mode."""
    enabled = not settings.bilingual
    ADDON.setSettingBool("bilingual", enabled)
    message = tr(32653 if enabled else 32654)
    status = get_status()
    if service_running() and status.get("state") in ("running", "partial") and status.get("video") == video:
        # A translation of this video is in progress: the service reloads it in the new mode.
        notify_service("display", {"bilingual": enabled})  # 0.40.2~beta1: the subtitle shows it, no message
        return
    last = last_output()
    path = last.get("bilingual" if enabled else "simple") if last.get("video") == video and video else None
    if path and xbmcvfs.exists(path):
        xbmcplugin.addDirectoryItem(handle, path, xbmcgui.ListItem(label=path), isFolder=False)
        _load_named(settings, video, path)
    else:
        notify("%s %s" % (message, tr(32655)))
        if service_running():
            notify_service("search_again", {})  # 0.39.0~beta2: nothing to reload: the list is shown again


def _browse(start_folder):
    path = xbmcgui.Dialog().browse(1, tr(32202), "files", "|".join(formats.EXTENSIONS), False, False, start_folder or "")
    return path if path and path != start_folder and filenames.is_subtitle(path) else None


def _ago(mtime):
    minutes = max(0, int((time.time() - mtime) // 60))
    if minutes < 60:
        return tr(32520, minutes)
    if minutes < 48 * 60:
        return tr(32521, minutes // 60)
    return tr(32522, minutes // 1440)


ORIGIN_COLORS = {
    finder.ORIGIN_VIDEO: "FFE0E0E0",
    finder.ORIGIN_STORAGE: "FFB0BEC5",
    finder.ORIGIN_TEMP: "FF90A4AE",
    finder.ORIGIN_ADDON: "FFCE93D8",
}


def local_origin(sub):
    """Where a local file comes from, e.g. "Downloaded by a4kSubtitles"."""
    if sub.origin == finder.ORIGIN_VIDEO:
        return tr(32516)
    if sub.origin == finder.ORIGIN_STORAGE:
        return tr(32517)
    if sub.origin == finder.ORIGIN_ADDON:
        return tr(32519, finder.addon_display_name(sub.addon))
    return tr(32518)


def _choose_local(target, settings):
    """Second window: every file found in the folders, with its origin. Returns (path, origin)."""
    found = finder.find_local(target, settings.cache(), settings.include_other_addons)
    if not found:
        notify(tr(32546))
        return None, None
    items = []
    for sub in found:
        details = [lang_name(sub.language) if sub.language else tr(32542),
                   colored(local_origin(sub), ORIGIN_COLORS.get(sub.origin)), _ago(sub.mtime)]
        if sub.mismatch:
            if sub.episode:
                details.append("/!\\ " + tr(32524, sub.episode[0], sub.episode[1]))
            else:
                details.append("/!\\ " + tr(32525))
        else:
            details.append(tr(32523, max(0, min(5, int(round((sub.score or 0) / 4.0))))))
        if sub.language and languages.same_language(sub.language, target):
            details.append(tr(32526, lang_name(target)))
        item = xbmcgui.ListItem(label=sub.name, label2=" · ".join(details))
        item.setArt({"icon": "DefaultSubtitles.png"})
        items.append(item)
    index = xbmcgui.Dialog().select(tr(32531), items, useDetails=True)
    if index < 0:
        return None, None
    sub = found[index]
    return sub.path, "%s · %s" % (local_origin(sub), sub.name)


def _confirm(path, target, origin):
    """Show the chosen file before translating it. Returns "translate", "load" or None."""
    try:
        text, _ = formats.decode(read_bytes(path))
    except Exception:
        notify(error_message("invalid_subtitle"), error=True, in_box=True)
        return None
    detected = filenames.language_from_filename(path) or langdetect.detect(text[:20000])
    if detected and languages.same_language(detected, target):
        question = tr(32529, lang_name(target))
        action = "load"
    else:
        question = "%s\n%s" % (tr(32527), tr(32528, lang_name(detected) if detected else tr(32542),
                                                lang_name(target)))
        action = "translate"
    message = "%s\n%s\n%s" % (question, tr(32530, origin), path)
    return action if xbmcgui.Dialog().yesno(ADDON_NAME, message) else None


def _set_aside_lines(handle, settings, target, outcome):
    """Options lines "2 service(s) set aside: put back..." and "1 source(s) set aside: put back..."
    (0.29.0, user request), only when some are."""
    try:
        services = len(engine_health.set_aside(settings))
    except Exception as err:  # never lose the results for this line
        log.debug("Services set aside: %s", err)
        services = 0
    sources = len(getattr(outcome, "switched_off", None) or [])
    for count, param, string in ((services, "set_aside", 33207), (sources, "sources_set_aside", 33213)):
        if count:
            url = _plugin_url(action="download", target=target, **{param: "1"})
            xbmcplugin.addDirectoryItem(handle, url, _language_item(target, tr(string, count), url, "0", label=""),
                                        isFolder=False)


def download(handle, params, settings):
    target = languages.normalize(params.get("target")) or settings.resolve_target()
    video = finder.playing_video()
    if params.get("info"):
        xbmcgui.Dialog().textviewer(tr(32510), home_window().getProperty(LAST_SEARCH_PROPERTY) or "?")
        return
    if params.get("toggle"):
        _toggle_bilingual(handle, settings, video)
        return
    if params.get("refresh"):
        online.clear_cache()
        notify(tr(32780), time_ms=7000)
        return
    if params.get("noop"):  # section title
        return
    if params.get("help") or params.get("keys"):  # "keys": lists made by older versions
        _help(settings, target)
        return
    if params.get("set_aside") or params.get("sources_set_aside"):
        from . import tools

        if params.get("set_aside"):
            tools.manage_set_aside(settings)
        else:
            tools.manage_sources_set_aside(settings)
        online.clear_cache()  # sources put back: the next search asks them again
        return
    if params.get("cards_toggle"):  # 0.39.0~beta1: Context Cards on / off from the results, like the display
        _toggle_cards(settings)
        return
    if params.get("options"):  # 0.39.0~beta1: the rare lines, in one menu
        _more_options(handle, settings, target, params)
        return
    if params.get("ear_sync"):  # 0.39.2~beta8: the service asks, the video goes on
        if service_running():
            notify_service("ear_sync", {})
            # 0.39.2~beta10 (user request): the results close by themselves (a Back on them closed the box too)
            # 0.40.1~beta1 (user report, Estuary: the subtitle menu of the player stays under it): all of them
            xbmc.executebuiltin("Dialog.Close(all,true)")
        return
    if params.get("help_ear"):  # 0.40.3~beta1
        from .tools import show_help

        show_help("ear")
        return
    if params.get("voiceover_test"):  # feature/lektor, step 1: can a sound be heard over the video?
        from .voiceover import ask

        ask(service_running, notify_service)  # 0.1.2: by the service once the video plays again
        return
    if params.get("calibrate"):  # 0.39.2~beta12: "Measure my reaction time"
        measure_reaction()
        return
    if params.get("heard"):  # 0.39.2~beta5: "Language heard: ... (change)"
        if video and ask_heard(settings, target, video) is not None and service_running():
            notify_service("heard", {})  # the cards follow it
            notify_service("search_again", {})
        return
    if params.get("cards_now"):  # Context Cards for the subtitle shown, made by the service (0.37.0~beta14)
        if service_running():
            notify_service("cards_now", {})
            notify(tr(33346), time_ms=4000, in_box=True)
        return
    if params.get("settings"):
        ADDON.openSettings()
        online.clear_cache()  # new keys, sources or languages: the next search starts afresh
        return
    if params.get("more"):
        chosen = _more(params["more"], target, settings, params.get("more_lang"))
        if not chosen:
            return
        params = dict(params, **chosen)
    if params.get("wide"):
        chosen = _wide(target, settings)
        if not chosen:
            return
        params = dict(params, **chosen)
    if service_running() and any(params.get(k) for k in ("pair", "bilingual_translate", "embedded", "local",
                                                           "browse", "provider", "src")):
        notify_service("subtitle_chosen", {})  # 0.39.2~beta18: sync by ear starts again for this subtitle
    if params.get("pair"):
        stored = pairing.stored_data()
        if pairing.missing(target, stored.get("audio"), pairing.stored_results(), finder.embedded_tracks(video)):
            # No pair possible any more (lists made before the results changed): translate instead.
            notify(tr(32930), time_ms=6000, in_box=True)
            params = dict(params, pair="", bilingual_translate="1")
    if params.get("bilingual_translate"):
        stored = pairing.stored_data()
        # 0.40.9~beta1 (user request): the video's track in the audio's language first (always in sync)
        theirs = pairing.own_tracks(finder.embedded_tracks(video), stored.get("audio"), settings) \
            if stored.get("audio") else []
        if theirs:
            params = dict(params, embedded=str(theirs[0].number), asis="")
        else:
            best = _best_to_translate(pairing.stored_results(), target, stored.get("audio"), settings)
            if best is None:
                notify(tr(32926), time_ms=7000)
                return
            params = dict(params, provider=best.provider, ref=best.ref, lang=best.language, name=best.release,
                          direct="")
    src = origin = rest = None
    if params.get("pair"):
        audio = pairing.stored_data().get("audio")
        if params["pair"] != "choose" and not pairing.online_pair_possible(target, audio):
            # 0.40.9~beta1 (user request): the text tracks of the video make the pair (with the other language online)
            chosen = _pair_with_tracks(settings, video, target, audio, params)
        else:
            chosen = (pairing.choose if params["pair"] == "choose" else pairing.automatic)(
                settings, target, video, finder.current_media())
        if not chosen:
            return
        if chosen[0] == "load":
            xbmcplugin.addDirectoryItem(handle, chosen[1], xbmcgui.ListItem(label=chosen[1]), isFolder=False)
            _load_named(settings, video, chosen[1])
            _usage(video, a="pair", lang="%s-%s" % (pairing.stored_data().get("audio") or "", target),
                   qs=params.get("qs"))
            from . import context_cards

            if context_cards.enabled(settings) and settings.cards_auto and service_running():
                # 0.39.0~beta2 (user report): bilingual without translation gets its Context Cards too (the pair
                # is written like a translation: the service adds the cards to both versions)
                notify_service("cards_now", {"quiet": True})
            return
        src, origin, action = chosen[1], chosen[2], "translate"  # no synchronised pair: translate the original
    elif params.get("embedded") and params.get("asis"):  # beta18: read as it is, with Context Cards
        # beta19 (user's log: a track of a debrid stream was "too slow" to extract in 20 s): Kodi shows its own
        # track at once, the service reads it in the background for the cards. Extracted only when Kodi's
        # list cannot be matched.
        # 0.40.8~beta3 (user report: "the download failed", Kodi says so whenever an add-on gives no file): a video
        # on the device is extracted (a few seconds) and given as a file; a stream keeps Kodi's own track, the
        # subtitle window is closed and the box says it is shown (Kodi's "Download failed" may still pass by).
        # 0.40.8~beta4 (user request): a stream is first read for QUICK_TRACK_SECONDS; quick enough, it is given as a
        # file too (no error); else Kodi's own track at once, and the reading goes on in the background for the cards.
        if not finder.is_browsable(video):
            # 0.40.9~beta1 (user request): an online subtitle equivalent to the track (same moments) is downloaded
            # in a second instead
            started = time.time()
            src = _equivalent_of_track(settings, params["embedded"], video)
            if src:
                origin = tr(33514, _code(params.get("lang") or target))
            elif time.time() - started < 3:
                src, origin, rest = _extract_embedded(params["embedded"], video, whole=True,
                                                      seconds=QUICK_TRACK_SECONDS, quiet=True)
            if not src and _show_video_track(params["embedded"], video):
                _usage(video, a="asis", src="track", lang=params.get("lang"), qs=params.get("qs"))  # 0.40.6~beta2
                if service_running():
                    notify_service("cards_track", {"video": video, "number": str(params["embedded"])})
                xbmc.executebuiltin("Dialog.Close(all,true)")
                notify(tr(33511, _code(params.get("lang") or target)), time_ms=4000, in_box=True)
                return
        if not src:
            src, origin, rest = _extract_embedded(params["embedded"], video, whole=True)
        action = "load" if src else None
    elif params.get("embedded"):
        src, origin, rest = _extract_embedded(params["embedded"], video)
        action = "translate" if src else None
        params = dict(params, name=os.path.splitext(basename(video.split("?")[0]))[0])
    elif params.get("local"):
        src, origin = _choose_local(target, settings)
        action = _confirm(src, target, origin) if src else None
    elif params.get("browse"):
        src = _browse(dirname(video) if finder.is_browsable(video) else "")
        origin = src
        action = _confirm(src, target, tr(32547)) if src else None
    elif params.get("provider"):
        provider_name = settings.provider(params["provider"]).name
        origin = online.origin_label(provider_name, params.get("name", ""), params.get("lang"))
        src = online.fetch(settings, params["provider"], params.get("ref"), params.get("lang"),
                           params.get("name", ""), finder.current_media())
        src = _sync_on_video(settings, video, src, params)  # 0.39.2~beta8
        action = "load" if params.get("direct") else "translate"
        if action == "load" and src:  # 0.40.2~beta2: a pair made later prefers this subtitle
            pairing.remember_choice(pairing.CHOSEN_PROPERTY, video, params)
    else:  # older URLs
        src = params.get("src") or None
        origin = src
        action = "translate"
    if not src or not action:
        return
    _usage(video, a=("asis" if action == "load" else
                     "bitrans" if params.get("bilingual_translate") or params.get("pair") else
                     "track" if params.get("embedded") else "translate"),
           src=(params.get("provider") or ("track" if params.get("embedded") else
                                            "device" if params.get("local") else "file" if params.get("browse") else "")),
           lang=params.get("lang") if action == "load" else "%s-%s" % (params.get("lang") or "", target),
           qs=params.get("qs"))  # 0.40.8~beta1: the line of "Quick select" used
    if action == "load":
        # In a language read without translation (the target, or one of Kodi's languages).
        # 0.40.2~beta1 (user request: fewer messages): no "Subtitle loaded": it is shown
        src = without_sdh(settings, src)  # 0.40.9~beta2 (user request): "Remove hearing-impaired notes" here too
        xbmcplugin.addDirectoryItem(handle, src, xbmcgui.ListItem(label=src), isFolder=False)
        _cards_as_is(settings, video, src, params.get("lang"), target, origin,
                     vo=params.get("vo") or params.get("asis")
                     or (params.get("provider") and _in_original_version(params.get("lang"), target)))
        return
    release = params.get("name") or os.path.splitext(basename(src))[0]
    paused = _pause(settings)
    try:
        path = None
        if service_running():
            path = _translate_with_service(src, target, video, settings, origin, release, rest)
        if path is False or not service_running():
            path = _translate_here(src, target, video, settings, origin, release)
    finally:
        if paused:
            _resume()
    if path:
        item = xbmcgui.ListItem(label=path)
        xbmcplugin.addDirectoryItem(handle, path, item, isFolder=False)
        _load_named(settings, video, path)


def _usage(video, **fields):
    """0.40.5~beta4 (user request): a choice made here, told to the service for the usage statistics of this
    video (sent once when it stops, if the setting allows it). Never a title, a file name or a key."""
    if video and service_running():
        notify_service("usage", dict(fields, video=video))


def _toggle_cards(settings):
    """Turn the Context Cards on or off; turned on during playback, the cards of the subtitle shown are made at
    once (what "Make the Context Cards now" did)."""
    from . import context_cards

    enabled = not context_cards.enabled(settings)
    ADDON.setSettingBool("cards_enabled", enabled)  # 0.40.2~beta1: the switch of the list shows it
    if service_running():
        if enabled and finder.playing_video():
            notify_service("cards_now", {"quiet": True})
        notify_service("search_again", {})  # 0.39.0~beta2: the list shows the new state (stars, switch)


def _more_options(handle, settings, target, params):
    """"More options...": help, search again (results from memory). 0.40.7~beta4 (user request, replaces the
    0.39.1~beta1 decision): "Make the Context Cards now" too, during playback when the cards are on."""
    from . import context_cards

    entries = [("help", tr(32880))]
    if params.get("cached"):
        entries.append(("refresh", tr(32779, int(params.get("age") or 0))))
    entries.append(("help_ear", tr(33486)))  # 0.40.3~beta1: the help of the sync by ear
    entries.append(("calibrate", tr(33461)))  # 0.39.2~beta12: reaction time for sync by ear
    if features.SPOKEN:  # feature/lektor (prototype)
        entries.append(("voiceover_test", tr(33534)))
    if settings.bilingual:  # 0.40.8~beta1 (user request): from the former "Bilingual" section
        entries.append(("pair_choose", tr(33509, _code(target), _code(audio_language(target)))))
    video = finder.playing_video()  # "Synchronise by ear": in the options directly (0.39.2~beta11)
    if video and context_cards.enabled(settings):
        entries.append(("cards_now", tr(33335)))
    if video and audio_without_language():  # 0.39.2~beta5: the language heard, said by the user
        said = chosen_heard(video)
        entries.append(("heard", tr(33436, lang_name(said) if said and said != UNKNOWN else tr(33437))))
    index = xbmcgui.Dialog().select(tr(33426), [label for _, label in entries])
    if index < 0:
        return
    if entries[index][0] == "pair_choose":
        download(handle, {"pair": "choose", "target": target}, settings)
        return
    download(handle, {entries[index][0]: "1", "target": target}, settings)


def interface_sounds_heard():
    """Kodi plays its interface sounds now (0.39.2~beta14, user report: sounds off): Settings > System > Audio >
    "Play GUI sounds": 0 never, 1 only when playback is stopped (default), 2 always (not with passthrough)."""
    from .common import kodi_setting

    try:
        mode = int(kodi_setting("audiooutput.guisoundmode"))
    except (TypeError, ValueError):
        return False
    try:
        playing = xbmc.Player().isPlayingVideo()
    except Exception:
        playing = True
    if mode == 1:
        return not playing
    return mode == 2 and not (playing and kodi_setting("audiooutput.passthrough"))


def measure_reaction(beeps=5, sleep=None, clock=None, visual=None):
    """"Measure my reaction time" (0.39.2~beta12, user request): 5 beeps at random intervals, OK on each one, with
    the remote used to watch; their median plus the time to recognise a line is saved (sync by ear).

    0.39.2~beta13 (user report: no beep with audio passthrough): during playback Kodi plays no interface sound
    (passthrough, or "Play GUI sounds: only when playback stopped", its default): the signal is then shown in the
    box ("NOW"), the beep only when nothing plays."""
    import random
    import threading

    from . import resync
    from .common import ADDON_PATH
    from .toast import XML, _dialog_base

    sleep = sleep or time.sleep
    clock = clock or time.time
    if visual is None:
        visual = not interface_sounds_heard()
    waiting = 33466 if visual else 33462
    beep = os.path.join(ADDON_PATH, "resources", "media", "beep.wav")
    state = {"beep_at": None, "samples": [], "stop": False}

    class Box(_dialog_base()):
        def onInit(self):
            thread = threading.Thread(target=run)
            thread.daemon = True
            thread.start()

        def onAction(self, action):
            try:
                action_id = action.getId()
            except Exception:
                return
            if action_id == 7:
                if state["beep_at"] is not None:
                    state["samples"].append(clock() - state["beep_at"])
                    state["beep_at"] = None
            elif action_id in (9, 10, 92):  # back / previous menu: stopped
                state["stop"] = True
                self.close()

    box = Box(XML, ADDON_PATH, "Default", "1080i")

    def run():
        for number in range(1, beeps + 1):
            box.setProperty("text", tr(waiting, number, beeps))
            sleep(random.uniform(2.0, 5.0))
            if state["stop"]:
                return
            if visual:
                box.setProperty("text", tr(33467))
            state["beep_at"] = clock()
            if not visual:
                xbmc.playSFX(beep, False)
            sleep(1.5)
            state["beep_at"] = None
        box.close()

    box.setProperty("text", tr(waiting, 1, beeps))
    box.doModal()
    reaction = resync.reaction_from(state["samples"])
    if reaction is None:
        notify(tr(33464), time_ms=6000, in_box=True)
        return None
    ADDON.setSettingInt("ear_reaction_ms", reaction)
    notify(tr(33463, reaction), time_ms=6000, in_box=True)  # 0.40.4~beta7: in the box during playback
    log.info("Reaction time measured: %d ms (%s)", reaction, ", ".join("%.2f" % s for s in state["samples"]))
    return reaction


def _sync_on_video(settings, video, src, chosen=None):
    """0.39.2~beta8 (user request): a downloaded subtitle aligned on a text track of the video (in sync by
    nature, any language), shift and speed. Returns the corrected copy (same name), or ``src``. 2026-12-16 (user
    request): a stream whose tracks are not read: aligned on the index of its track (the start times of its lines,
    a few requests)."""
    from .. import formats
    from ..subtitle import compose_srt

    from . import resync

    whole = resync.allowed(settings, video)
    if not src:
        return src
    if not (whole or resync.index_allowed(settings, video)) or not finder.embedded_tracks(video):
        return _sync_on_own_version(settings, video, src, chosen)
    dialog = xbmcgui.DialogProgress()
    dialog.create(ADDON_NAME, tr(33446))
    try:
        cues = formats.parse_any(read_text(src))
        found = resync.align(settings, video, cues, should_stop=dialog.iscanceled) if whole else \
            resync.align_index(settings, video, cues)
    except Exception as err:
        log.info("Sync on the video: %s", err)
        found = None
    finally:
        dialog.close()
    if not found:
        return _sync_on_own_version(settings, video, src, chosen)
    alignment, number = found
    if not alignment.shifted:
        log.info("Sync on the video: %s already in sync", basename(src))
        return src
    folder = "special://temp/subtranslate/synced/"
    ensure_dir(folder)
    path = folder + os.path.splitext(basename(src))[0] + ".srt"
    write_text(path, compose_srt(resync.apply(cues, alignment)))
    notify(tr(33447, int(number), pairing._shift_text(alignment)), time_ms=7000, in_box=True)
    log.info("Sync on the video: %s moved on track %s (%r)", basename(src), number, alignment)
    return path


OWN_VERSION_TRIES = 2  # subtitles of the video's own version downloaded at most as a timing reference


def _sync_on_own_version(settings, video, src, chosen):
    """2026-12-16 (user request): a subtitle of another version chosen in the window, not put in sync on the video
    (no track): put in sync on a subtitle of the video's own version in another language, from the same search
    (the lines start at the same moments whatever the language; sources with a small daily quota last). Returns
    the corrected copy, or ``src``."""
    from ..subtitle import compose_srt
    from . import pairing, resync
    from .. import sync

    media = finder.current_media()
    if not src or not chosen or not chosen.get("provider") or media is None:
        return src
    release = chosen.get("name", "")
    mine = providers.SubtitleResult(chosen["provider"], chosen.get("ref"), chosen.get("lang"), release)
    if online.suitable(mine, media) or not matching.same_video(release, media):
        return src  # its own version (in sync), or a name that does not say this video
    data = pairing.stored_data()
    if data.get("video") and data.get("video") != video:
        return src
    refs = [r for r in pairing.stored_results() if (r.provider, r.ref) != (mine.provider, mine.ref)
            and online.suitable(r, media)]
    refs.sort(key=lambda r: r.provider in pairing.UNLIMITED_FIRST)
    if not refs:
        return src
    try:
        cues = formats.parse_any(read_text(src))
    except Exception:  # noqa: BLE001
        return src
    for ref in refs[:OWN_VERSION_TRIES]:
        try:
            ref_path = online.fetch(settings, ref.provider, ref.ref, ref.language, ref.release, media)
            alignment = sync.estimate(formats.parse_any(read_text(ref_path)), cues) if ref_path else None
        except Exception:  # noqa: BLE001
            log.info("Sync on your version: reference not used", exc_info=True)
            continue
        log.info("Sync on your version: %s (%s): %r", ref.release, ref.language, alignment)
        if alignment is None or not alignment.usable:
            continue
        if not alignment.shifted:
            return src
        folder = "special://temp/subtranslate/synced/"
        ensure_dir(folder)
        path = folder + os.path.splitext(basename(src))[0] + ".srt"
        write_text(path, compose_srt(resync.apply(cues, alignment)))
        notify(tr(33806, online.close_label(mine, media), lang_name(ref.language)), time_ms=7000, in_box=True)
        return path
    return src


def _in_original_version(lang, target):
    """A subtitle in the language of the audio of the last search (read as is: its Context Cards are always made)."""
    vo = original_language(pairing.stored_data().get("audio"), target)
    return bool(vo and lang and languages.same_language(lang, vo))


def _cards_as_is(settings, video, src, lang, target, origin, vo=False):
    """Context Cards (0.37.0) for a subtitle loaded as is: made by the service. 0.39.2~beta3 (user request): also
    a subtitle in your language, the cards then come from the original version (the service decides)."""
    from . import context_cards

    if not (video and service_running()) or not lang:
        return
    payload = {"video": video, "src": src, "lang": languages.normalize(lang) or lang, "target": target,
               "origin": origin or "", "vo": bool(vo)}
    # 0.39.2~beta19 (user report): the service knows it also without the cards (sync by ear)
    notify_service("cards_as_is" if context_cards.enabled(settings) else "as_is_loaded", payload)


def _load_named(settings, video, path):
    """Kodi renames the file chosen in this window ("<video>.fr" / "TempSubtitle.fr"): the service then
    adds SubTranslate's copy, named "EN»FR Dune 2021 1080p WEBRip EVO", and shows it (with the other
    version when both are loaded)."""
    from .common import OUTPUT_DIR

    if not path or not path.startswith(OUTPUT_DIR) or not service_running():
        return
    last = last_output()
    alternate = ""
    if settings.load_both and path in (last.get("simple"), last.get("bilingual")):
        alternate = last["bilingual"] if path == last.get("simple") else last.get("simple", "")
    notify_service("named", {"video": video, "path": path, "alternate": alternate})


_KEY_RE = re.compile(r"((?:api_?key|apikey|token|key)=)[^&\s]+", re.I)


def _hide_keys(value):
    """0.39.2~beta6 (user's log: a SubDL key in a download reference): keys never written to the log."""
    return _KEY_RE.sub(r"\1***", value) if isinstance(value, str) else value


def _pause(settings):
    """Pause the video while the user waits (if enabled); True if paused."""
    player = xbmc.Player()
    if settings.pause_while_waiting and player.isPlayingVideo() and not xbmc.getCondVisibility("Player.Paused"):
        player.pause()
        return True
    return False


def _resume():
    if xbmc.getCondVisibility("Player.Paused"):
        xbmc.Player().pause()


def _ask_continue():
    """True: continue playback now; False: wait for the whole file."""
    wait = xbmcgui.Dialog().yesno(ADDON_NAME, "%s\n%s" % (tr(32320), tr(32321)),
                                  nolabel=tr(32322), yeslabel=tr(32323), autoclose=15000)
    return not wait


def _translate_with_service(src, target, video, settings, origin=None, release=None, rest=None):
    """Let the background service translate; returns a path, None, or False (service unavailable)."""
    request_id = "req-%d" % int(time.time() * 1000)
    mode = settings.progress_mode  # ask / progressive / wait
    target_name = lang_name(target)
    notify_service("translate", {"id": request_id, "src": src, "target": target, "video": video,
                                 "mode": "wait" if mode == "wait" else "progressive", "origin": origin,
                                 "release": release or "", "embedded": rest})
    heading = "%s\n%s" % (tr(32530, origin or basename(src)), tr(32203, target_name))
    dialog = progress_dialog()
    dialog.create(ADDON_NAME, heading)
    monitor = xbmc.Monitor()
    started = time.time()
    try:
        while not monitor.abortRequested():
            status = get_status()
            if status.get("id") != request_id:
                if time.time() - started > SERVICE_TIMEOUT:
                    log.warning("Service did not answer, translating in the subtitle dialog")
                    return False
            else:
                state = status.get("state")
                total = status.get("total") or 0
                done = status.get("done") or 0
                extra = progress.lines(done, time.time() - started, status.get("activity"))
                dialog.update(int(done * 100 / total) if total else 0, "\n".join(
                    [heading, tr(32204, status.get("engine", ""), done, total)] + extra))
                if state == "error":
                    notify(error_message(status.get("error"), status.get("message")), error=True, time_ms=8000,
                           in_box=True)
                    return None
                if state == "done":
                    if settings.notify and not status.get("cached"):  # 0.40.2~beta1: from the cache: seen at once
                        notify(finished_message(status.get("source"), target, origin, status.get("engines")),
                               in_box=True)
                    return status.get("path")
                if state == "partial" and mode != "wait":
                    if mode == "progressive" or _ask_continue():
                        notify_service("attach", {"id": request_id})
                        if settings.notify:
                            notify(tr(32324, target_name), in_box=True)
                        return status.get("path")
                    mode = "wait"
            if dialog.iscanceled():
                notify_service("cancel", {"id": request_id})
                notify(tr(32207), in_box=True)
                return None
            monitor.waitForAbort(0.2)
    finally:
        dialog.close()
    return None


def _translate_here(src, target, video, settings, origin=None, release=None):
    """Translate the whole file in the subtitle dialog (service not running)."""
    text, enc = encoding.decode(read_bytes(src))
    log.info("Translating %s (%s) to %s", basename(src), enc, target)
    target_name = lang_name(target)
    heading = "%s\n%s" % (tr(32530, origin or basename(src)), tr(32203, target_name))
    dialog = progress_dialog()
    dialog.create(ADDON_NAME, heading)
    monitor = xbmc.Monitor()

    started = time.time()
    state = {"activity": None, "done": 0}

    def show(done, total, engine_name):
        percent = int(done * 100 / total) if total else 100
        state["done"] = done
        dialog.update(percent, "\n".join([heading, tr(32204, engine_name, done, total)]
                                         + progress.lines(done, time.time() - started, state["activity"])))

    health = engine_health.event_handler(settings, engine_health.notifier(settings))

    def on_event(kind, engine, data):
        health(kind, engine, data)
        act = progress.activity(kind, engine, data)
        if act is not None:
            state["activity"] = act
            show(state["done"], getattr(job_ref[0], "total", 0) if job_ref else 0, engine.name)

    job_ref = []

    translator = pipeline.Translator(
        settings.engine_chain(),
        cache=settings.cache(),
        max_failures=settings.service_failures,
        is_cancelled=lambda: dialog.iscanceled() or monitor.abortRequested(),
        sleep=lambda s: monitor.waitForAbort(s),
        logger=log,
        on_event=on_event,
    )
    try:
        job = translator.start(text, settings.pipeline_options(target, video))
        job_ref.append(job)
        show(job.done_count, job.total, job.engine_name)
        while not job.complete:
            job.run_next()
            show(job.done_count, job.total, job.engine_name)
        result = job.finalize()
    except pipeline.Cancelled:
        dialog.close()
        notify(tr(32207), in_box=True)
        return
    except pipeline.TranslationError as err:
        dialog.close()
        log.error("Translation failed: %s (%s)", err, err.code)
        notify(error_message(err.code, str(err)), error=True, time_ms=8000, in_box=True)
        return
    except Exception:
        dialog.close()
        log.exception("Unexpected error")
        notify(tr(32217, "?"), error=True, in_box=True)
        return
    dialog.close()

    ensure_dir(TEMP_DIR)
    source_lang = result.detected_source or getattr(job, "detected", None) or filenames.language_from_filename(src)
    base = filenames.OutputNames(new_output_folder(), target, source_lang,
                                 release or os.path.splitext(basename(src))[0])
    out_path, final, _ = write_both_outputs(settings, base, job.source_cues, result.text)
    remember_output(video, base, target)
    add_usage(result.usage)
    if settings.save_next_to_video and finder.is_browsable(video):
        copy = join(dirname(video), filenames.output_name(src, target, video, settings.output_extension))
        try:
            write_text(copy, final)
        except Exception as err:  # read-only share, etc.
            log.warning("Cannot save %s: %s", copy, err)

    if not result.from_cache:
        add_history(video, origin or basename(src), result.detected_source, target, result.engines_used, result.cues)
    if settings.notify and not result.from_cache:  # 0.40.2~beta1: from the cache: seen at once
        notify(finished_message(result.detected_source, target, origin, result.engines_used), in_box=True)
    return out_path


def run(argv=None):
    argv = argv or sys.argv
    handle = int(argv[1])
    params = dict(parse_qsl(argv[2].lstrip("?"))) if len(argv) > 2 else {}
    from . import variant

    if variant.blocked():  # feature/lektor: the VoiceOver variant while SubTranslate is enabled
        variant.warn()
        xbmcplugin.endOfDirectory(handle)
        return
    settings = Settings()
    setup_logging(settings.debug)
    action = params.get("action")
    log.debug("Action %s %s", action, {k: _hide_keys(v) for k, v in params.items() if k != "src"})
    started = time.time()
    from ..http import STOP

    STOP.clear()  # a fresh start (Kodi normally runs each action in a new interpreter)
    searching = action in ("search", "manualsearch")
    added = [0]
    original_add = xbmcplugin.addDirectoryItem
    if searching:
        def counting_add(*args, **kwargs):
            added[0] += 1
            return original_add(*args, **kwargs)
        xbmcplugin.addDirectoryItem = counting_add
    try:
        if searching:
            search(handle, params, settings)
        elif action == "download":
            download(handle, params, settings)
    finally:
        xbmcplugin.addDirectoryItem = original_add
        _stop_background(action, started)
        xbmcplugin.endOfDirectory(handle)
        if searching and added[0]:
            # 0.33.0: Kodi sometimes loses the list it receives (a race in its subtitle window, more
            # likely when the results come at once from memory); the service checks it is shown.
            import json

            home_window().setProperty(SHOWN_PROPERTY, json.dumps({"at": time.time(), "count": added[0]}))


def _stop_background(action, started):
    """Stop the work still running in the background (0.28.1): Kodi shows the list only once every Python
    thread of the script has ended (it waits up to 30 s), so a slow source, the fingerprint of the video,
    its tracks or the folders would keep the window on "Searching". Logs what was still running."""
    import threading

    from ..http import STOP

    if action in ("search", "manualsearch"):  # the only action that leaves work in the background
        STOP.set()
    others = [t for t in threading.enumerate() if t is not threading.current_thread()]
    log.info("Action %s done in %.1f s%s", action, time.time() - started,
             "; stopping %d background task(s)" % len(others) if others else "")
