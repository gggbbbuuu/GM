# -*- coding: utf-8 -*-
"""List the subtitle files found in folders, with their origin.

Nothing is chosen automatically: the user picks the file to translate.
Folders: the folder of a local video, Kodi's subtitle folder, and (option)
Kodi's temporary folder and the data folders of the other subtitle add-ons
(a4kSubtitles, OpenSubtitles...), where they leave the files they download.
"""
import logging
import os
import time

import xbmc
import xbmcvfs

from .. import filenames, formats, langdetect, matching
from . import ADDON_ID
from .common import basename, dirname, join, kodi_setting, media_info, read_bytes

log = logging.getLogger("subtranslate")

ORIGIN_VIDEO, ORIGIN_STORAGE, ORIGIN_TEMP = 0, 1, 2
_STREAM_PREFIXES = ("http://", "https://", "plugin://", "pvr://", "rtmp://", "rtsp://", "upnp://")


def playing_video():
    player = xbmc.Player()
    try:
        if player.isPlayingVideo():
            return player.getPlayingFile()
    except RuntimeError:
        pass
    return ""


def current_media(resolve=True):
    """MediaRef of the video being played (None when nothing plays). 2026-12-14 (user request): a link with no file
    name (a debrid link "dl?file=..."): the name the server gives for it (``stream_name``)."""
    video = playing_video()
    if not video:
        return None
    info = media_info()
    media = matching.MediaRef.from_info(info, video)
    if not matching.release_like(media.filename):
        name = stream_name(video, fetch=resolve)
        if name:
            media = matching.MediaRef(title=info.get("title"), show=info.get("show"), season=info.get("season"),
                                      episode=info.get("episode"), year=info.get("year"), filename=name,
                                      imdb=info.get("imdb"), tmdb=info.get("tmdb"), tvdb=info.get("tvdb"))
    return media


STREAM_NAME_PROPERTY = "%s.streamname" % ADDON_ID
STREAM_NAME_TIMEOUT = 5  # seconds for the one request asking the server for the name of the file
_MANIFESTS = (".m3u8", ".mpd", ".ism", ".f4m")


def _content_disposition_name(value):
    """The file name of a ``Content-Disposition`` header (``filename*=UTF-8''...`` first), or ""."""
    import re
    from urllib.parse import unquote

    match = re.search(r"filename\*\s*=\s*[^']*'[^']*'([^;]+)", value or "", re.I)
    if match:
        return unquote(match.group(1).strip().strip('"'))
    match = re.search(r'filename\s*=\s*"([^"]+)"', value or "", re.I) or re.search(r"filename\s*=\s*([^;]+)",
                                                                                   value or "", re.I)
    return match.group(1).strip() if match else ""


def stream_name(url, fetch=True, opener=None):
    """2026-12-14 (user request, links such as ``https://...debrid.it/dl?file=5hlg...``): the name of the file a
    streamed link gives, asked once to the server Kodi reads it from (one HEAD request, else the first byte with a
    GET; the headers Kodi was given with the link after "|"): its Content-Disposition, else the address after the
    redirections. Kept for the link (a window property, shared by the service and the subtitle window). "" when
    there is none, for a local file, a manifest (HLS / DASH) or another kind of link."""
    import json

    from .common import home_window

    if not url or not url.lower().startswith(("http://", "https://")):
        return ""
    base = url.split("|")[0]
    if base.lower().split("?")[0].endswith(_MANIFESTS):
        return ""
    window = home_window()
    try:
        cached = json.loads(window.getProperty(STREAM_NAME_PROPERTY) or "{}")
    except ValueError:
        cached = {}
    if cached.get("url") == base:
        return cached.get("name") or ""
    if not fetch:
        return ""
    name = _ask_stream_name(url, opener)
    window.setProperty(STREAM_NAME_PROPERTY, json.dumps({"url": base, "name": name}))
    log.info("Name of the streamed file: %s", name or "none given by the server")
    return name


def _ask_stream_name(url, opener=None):
    from urllib.parse import parse_qsl
    from urllib.request import Request, build_opener

    base, _, options = url.partition("|")
    headers = {"User-Agent": "Mozilla/5.0"}
    headers.update({k: v for k, v in parse_qsl(options, keep_blank_values=True) if k and v})
    opener = opener or build_opener()
    for method, extra in (("HEAD", {}), ("GET", {"Range": "bytes=0-0"})):
        try:
            response = opener.open(Request(base, headers=dict(headers, **extra), method=method),
                                   timeout=STREAM_NAME_TIMEOUT)
        except Exception as err:  # noqa: BLE001 - refused (405...), unreachable: the next way, or nothing
            log.debug("Name of the streamed file: %s refused (%s)", method, err)
            continue
        try:
            name = _content_disposition_name(response.headers.get("Content-Disposition", ""))
            if not matching.release_like(name):
                name = matching.filename_from_url(getattr(response, "url", "") or response.geturl())
            return name if matching.release_like(name) else ""
        finally:
            try:
                response.close()
            except Exception:  # noqa: BLE001
                pass
    return ""


def playing_since():
    """Approximate timestamp of the start of the current playback."""
    try:
        player = xbmc.Player()
        if player.isPlayingVideo():
            return time.time() - player.getTime()
    except RuntimeError:
        pass
    return None


FINGERPRINT_PROPERTY = "%s.fingerprint" % ADDON_ID


def _read_exact(handle, length):
    data = b""
    while len(data) < length:
        chunk = bytes(handle.readBytes(length - len(data)))
        if not chunk:
            break
        data += chunk
    return data


def video_fingerprint(path):
    """``(hash, size)`` of a video (local file or streaming URL), or None.

    Reads only the first and last 64 KiB through Kodi (range requests for a URL).
    The result is remembered for the video being played.
    """
    import json

    from .. import moviehash
    from .common import home_window

    if not path or path.lower().startswith(("plugin://", "pvr://", "rtmp://", "rtsp://", "upnp://")):
        return None
    try:
        cached = json.loads(home_window().getProperty(FINGERPRINT_PROPERTY) or "{}")
    except ValueError:
        cached = {}
    if cached.get("path") == path:
        return cached.get("hash"), cached.get("size")
    try:
        from ..http import check_stop

        check_stop()  # the list is already shown (0.28.1)
        handle = xbmcvfs.File(path)
        try:
            size = int(handle.size())
            if size < moviehash.CHUNK * 2:
                return None
            head = _read_exact(handle, moviehash.CHUNK)
            handle.seek(size - moviehash.CHUNK, 0)
            tail = _read_exact(handle, moviehash.CHUNK)
        finally:
            handle.close()
        value = moviehash.compute(size, head, tail)
    except Exception as err:  # unreadable stream, no range support...
        log.info("No fingerprint for %s: %s", path, err)
        return None
    home_window().setProperty(FINGERPRINT_PROPERTY, json.dumps({"path": path, "hash": value, "size": size}))
    log.debug("Fingerprint %s (%d bytes)", value, size)
    return value, size


def known_fingerprint(path):
    """2026-12-16: True when the fingerprint of ``path`` was computed (remembered for the video being played)."""
    import json

    from .common import home_window

    try:
        cached = json.loads(home_window().getProperty(FINGERPRINT_PROPERTY) or "{}")
    except ValueError:
        return False
    return bool(path) and cached.get("path") == path and bool(cached.get("hash"))


def is_browsable(path):
    return bool(path) and not path.lower().startswith(_STREAM_PREFIXES)


def _list_files(folder, depth, max_age=None, extensions=None):
    """Yield ``(path, mtime)`` of subtitle files under ``folder``."""
    from ..http import STOP

    if STOP.is_set():  # the list is already shown (0.28.1)
        return
    try:
        dirs, files = xbmcvfs.listdir(folder)
    except Exception:  # unreadable folder
        return
    now = time.time()
    for name in files:
        if STOP.is_set():
            return
        if not (name.lower().endswith(extensions) if extensions else filenames.is_subtitle(name)):
            continue
        path = join(folder, name)
        mtime = xbmcvfs.Stat(path).st_mtime()
        if max_age is None or now - mtime <= max_age:
            yield path, mtime
    if depth > 0:
        for name in dirs:
            for item in _list_files(join(folder, name), depth - 1, max_age, extensions):
                yield item


def _subtitle_addon_folders():
    """``[(folder, add-on id)]`` of the other subtitle add-ons' data folders."""
    root = "special://profile/addon_data/"
    try:
        dirs, _ = xbmcvfs.listdir(root)
    except Exception:
        return []
    return [(root + d + "/", d) for d in dirs if d.startswith("service.subtitles.") and d != ADDON_ID]


_ADDON_NAMES = {
    "service.subtitles.a4ksubtitles": "a4kSubtitles",
    "service.subtitles.opensubtitles_com": "OpenSubtitles",
    "service.subtitles.opensubtitles": "OpenSubtitles",
    "service.subtitles.addic7ed": "Addic7ed",
    "service.subtitles.subdl": "SubDL",
}


def addon_display_name(addon_id):
    if addon_id in _ADDON_NAMES:
        return _ADDON_NAMES[addon_id]
    return addon_id.replace("service.subtitles.", "").replace("_", " ").title()


class LocalSubtitle(object):
    """A subtitle file found in a folder, with where it comes from."""

    def __init__(self, path, origin, addon, mtime, language, text, score, episode):
        self.path = path
        self.origin = origin  # ORIGIN_VIDEO / ORIGIN_STORAGE / ORIGIN_TEMP / ORIGIN_ADDON
        self.addon = addon  # add-on id for ORIGIN_ADDON
        self.mtime = mtime
        self.language = language
        self.text = text
        self.score = score  # None: another episode / video
        self.episode = episode  # (season, episode) found in the name

    @property
    def name(self):
        return basename(self.path)

    @property
    def mismatch(self):
        return self.score is None


ORIGIN_ADDON = 3


def _sources(video, include_other_addons, max_age_hours):
    """``(sources, video_stem)``: folders to look into, as (folder, origin, add-on id, depth, max age)."""
    max_age = max_age_hours * 3600
    sources = []
    video_stem = None
    if is_browsable(video):
        video_stem = basename(video).rsplit(".", 1)[0].lower()
        sources.append((dirname(video), ORIGIN_VIDEO, None, 1, None))
    if kodi_setting("subtitles.storagemode") == 1:
        custom = kodi_setting("subtitles.custompath")
        if custom:
            sources.append((custom, ORIGIN_STORAGE, None, 0, None))
    if include_other_addons:
        sources.append(("special://temp/", ORIGIN_TEMP, None, 3, max_age))
        for folder, addon_id in _subtitle_addon_folders():
            sources.append((folder, ORIGIN_ADDON, addon_id, 3, max_age))
    return sources, video_stem


def _candidates(include_other_addons=True, max_age_hours=48):
    """``(path, mtime, origin, add-on id, video_stem)`` of the files to consider (not opened)."""
    video = playing_video()
    sources, video_stem = _sources(video, include_other_addons, max_age_hours)
    for folder, origin, addon_id, depth, age in sources:
        for path, mtime in _list_files(folder, depth, age):
            name = basename(path).lower()
            if "/subtranslate/" in path.replace("\\", "/"):
                continue  # our own temporary files
            if origin == ORIGIN_STORAGE and not (video_stem and name.startswith(video_stem)):
                continue  # Kodi's subtitle folder holds files of every video
            yield path, mtime, origin, addon_id, video_stem


def count_local(include_other_addons=True, max_age_hours=48):
    """Number of subtitle files in the folders, without opening them (fast: for the main list)."""
    return sum(1 for _ in _candidates(include_other_addons, max_age_hours))


def find_local(target, cache=None, include_other_addons=True, max_age_hours=48):
    """All subtitle files found in the folders, best match first. Nothing is chosen here.

    - the folder of the video, only for a local video (not for streaming);
    - Kodi's custom subtitle folder;
    - with ``include_other_addons``: Kodi's temporary folder and the data folders
      of the other subtitle add-ons (a4kSubtitles, OpenSubtitles...).
    Files of another episode are kept but flagged (``mismatch``); files produced
    by SubTranslate are left out.
    """
    video = playing_video()
    media = current_media()
    found = {}
    for path, mtime, origin, addon_id, video_stem in _candidates(include_other_addons, max_age_hours):
        name = basename(path).lower()
        try:
            text, _ = formats.decode(read_bytes(path))  # ASS/SSA/VTT read as SRT
        except Exception as err:
            log.debug("Cannot read %s: %s", path, err)
            continue
        if cache is not None and cache.is_own_output(text):
            continue  # one of our translations
        lang = filenames.language_from_filename(path) or langdetect.detect(text[:20000])
        score = matching.match_score(path, media)
        if origin == ORIGIN_VIDEO and video_stem and not name.startswith(video_stem):
            score = None  # another video of the same folder
        key = " ".join(text.split())[:2000]
        current = found.get(key)
        if current is None or origin < current.origin:
            found[key] = LocalSubtitle(path, origin, addon_id, mtime, lang, text, score,
                                       matching.parse_episode(name))

    def rank(c):
        return (c.mismatch, -(c.score or 0), c.origin, -c.mtime)

    result = sorted(found.values(), key=rank)
    log.debug("Video: %s - %d local subtitle(s)", video or "-", len(result))
    return result


# -- subtitle tracks embedded in the video ----------------------------------------------------------
_NOT_FILES = ("plugin://", "pvr://", "rtmp://", "rtsp://", "upnp://", "udp://", "rtp://")


class VideoReader(object):
    """Random access to the video through Kodi (local file, network share, or a URL with ranges)."""

    def __init__(self, path):
        self.handle = xbmcvfs.File(path)
        self.size = int(self.handle.size())
        if self.size <= 0:
            self.handle.close()
            raise IOError("unknown size")

    def read(self, offset, length):
        from ..http import check_stop

        check_stop()  # the list is already shown: stop reading (0.28.1)
        self.handle.seek(int(offset), 0)
        return _read_exact(self.handle, int(length))

    def close(self):
        self.handle.close()


def embedded_tracks(path):
    """Text subtitle tracks of the video that can be read quickly (``[]`` when none or unreadable)."""
    from .. import embedded

    if not path or path.lower().startswith(_NOT_FILES):
        return []
    try:
        reader = VideoReader(path)
    except Exception as err:
        log.debug("Embedded subtitles: cannot open %s: %s", path, err)
        return []
    try:
        return embedded.probe(reader)
    except Exception as err:  # not a video, damaged file...
        log.debug("Embedded subtitles of %s: %s", path, err)
        return []
    finally:
        reader.close()


EMBEDDED_WORKERS = 4  # connections at once (streaming: one request per subtitle line)
EMBEDDED_BEFORE_MS = 10000  # streaming: lines read first, around the position...
EMBEDDED_AFTER_MS = 5 * 60000  # ... the rest is read by the service, in the background
EMBEDDED_FOLDER = "special://temp/subtranslate/embedded/"


def is_stream(path):
    return (path or "").lower().startswith(("http://", "https://"))


def extract_embedded(video, track, position_ms=None, first_part=False, should_stop=None, deadline=None):
    """Extract ``track`` of ``video`` to a SRT file; ``(path, rest, stats)``.

    With ``first_part`` (a stream translated by the background service), only the lines around
    ``position_ms`` are read and ``rest`` (a dict) asks the service to read the whole track afterwards;
    otherwise the whole track, and ``rest`` is None. ``path`` is None when nothing was read.
    Raises ``embedded.NotQuick`` when stopped or too slow.
    """
    from .. import embedded, subtitle
    from .common import ensure_dir

    stream = is_stream(video)
    start_ms = end_ms = rest = None
    if first_part and stream:
        position = position_ms or 0
        start_ms, end_ms = max(0, position - EMBEDDED_BEFORE_MS), position + EMBEDDED_AFTER_MS
        if embedded.line_count(track, start_ms, end_ms) < 5:  # credits, a silent part...
            end_ms = position + 3 * EMBEDDED_AFTER_MS
        if embedded.line_count(track, start_ms, end_ms) < len(track.entries):
            rest = {"video": video, "track": track.number}
        else:
            start_ms = end_ms = None
    stats = {}
    reader = VideoReader(video)
    try:
        srt = embedded.extract(reader, track, should_stop=should_stop, deadline=deadline, start_ms=start_ms,
                               end_ms=end_ms, open_reader=(lambda: VideoReader(video)) if stream else None,
                               workers=EMBEDDED_WORKERS if stream else 1, stats=stats)
    finally:
        reader.close()
    log.info("Embedded track %s read%s: %s", track.number, " (first part)" if rest else "", stats)
    if not subtitle.parse_srt(srt):
        return None, None, stats
    ensure_dir(EMBEDDED_FOLDER)
    stem = os.path.splitext(basename(video.split("?")[0]))[0] or "video"
    path = EMBEDDED_FOLDER + "%s.track%s.%s.srt" % (stem, track.number, (track.language or "und").split("-")[0])
    handle = xbmcvfs.File(path, "w")
    try:
        handle.write(srt.encode("utf-8"))
    finally:
        handle.close()
    return path, rest, stats
