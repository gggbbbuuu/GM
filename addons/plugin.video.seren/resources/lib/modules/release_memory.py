"""
The release last played from each show, for "Keep the Same Release for Next Episodes".

The Home window property is quick but gone after a Kodi restart (and its name includes the add-on version), so the
name is also kept in cache.db. A cache problem must never stop playback: every cache call falls back to the property.

Phase 2: the stored record also carries the source's matching attributes (hash, release group, quality, source type,
codec, HDR), so the next episode can be matched by more than an exact release name. A legacy plain-string record (also
what the live-test SetProperty trick writes) is still accepted: recall_record() wraps it as {"title": the string},
which can only reach continuity tier 3 or 0 (Phase 1's behaviour, unchanged).
"""
import datetime
import re
import time

from resources.lib.modules import release_groups
from resources.lib.modules.globals import g

_RUNTIME_KEY = "last_resolved_release_title.{}"
_CACHE_KEY = "seren.last_release.{}"
_EXPIRATION = datetime.timedelta(days=60)
_PIN_KEY = "seren.release_pin.{}"
_PIN_EXPIRATION = datetime.timedelta(days=3650)

# extract_group() only matches a trailing "-GROUP"; anime releases instead lead with "[Group] Title ...".
_LEADING_GROUP_RE = re.compile(r"^\s*\[([^\]]+)\]")

# extract_group()'s _GROUP_RE keeps only the text after the LAST "-", so an untagged release ending in a hyphenated
# format word (WEB-DL, DTS-HD, MULTI-AUDIO, 60-FPS ...) reads as a fake one-word group. Deny the common fragments so
# two such releases don't falsely match on "group".
_GROUP_SUFFIX_DENY = frozenset((
    "dl", "rip", "ray", "hd", "hdhr", "hdma", "x", "audio", "sub", "fps", "cut", "air", "rated", "bit",
))

# Priority order for source["info"] tags that mark the source type and video codec (common/source_utils.py).
_SOURCE_TYPE_TAGS = ("REMUX", "BLURAY", "WEB", "HDTV", "DVDRIP", "PDTV", "CAM")
_CODEC_TAGS = ("HEVC", "AVC", "AV1", "VP9", "XVID", "DIVX")


def source_attributes(source):
    """The matching attributes of a source, all lowercase strings, "" when a value is unknown or untrustworthy."""
    title = source.get("release_title", "") if source else ""

    group = release_groups.extract_group(title)
    if not group:
        leading = _LEADING_GROUP_RE.match(title or "")
        group = leading.group(1) if leading else ""
    group = group.lower()
    if group in _GROUP_SUFFIX_DENY:
        group = ""

    quality = source.get("quality") if source else None
    if quality and "/" in quality:
        quality = quality.split("/")[0]
    quality = (quality or "").lower()

    info = set(source.get("info") or ()) if source else set()
    src = next((tag for tag in _SOURCE_TYPE_TAGS if tag in info), "").lower()
    codec = next((tag for tag in _CODEC_TAGS if tag in info), "").lower()
    hdr = "+".join(sorted({"DV", "HDR"} & info)).lower()

    return {"hash": str((source or {}).get("hash") or "").lower(), "group": group, "quality": quality,
            "src": src, "codec": codec, "hdr": hdr}


def _record(release_title, source, season):
    record = {"title": release_title, "season": season, "ts": int(time.time())}
    record.update(source_attributes(source) if source else {})
    return record


def recall(show_id):
    """The stored release name, or "" when nothing is stored."""
    return (recall_record(show_id) or {}).get("title", "")


def recall_record(show_id):
    """The stored release record (a dict with at least "title"), or None when nothing usable is stored."""
    value = g.get_runtime_setting(_RUNTIME_KEY.format(show_id))
    if isinstance(value, str) and value:
        return {"title": value}
    if isinstance(value, dict) and value.get("title"):
        return value
    try:
        value = g.CACHE.get(_CACHE_KEY.format(show_id))
        if value == g.CACHE.NOT_CACHED:
            return None
        if isinstance(value, str) and value:
            return {"title": value}
        if isinstance(value, dict) and value.get("title"):
            return value
    except Exception as e:
        g.log(f"Last release: could not read the saved name: {e}", "warning")
    return None


def remember(show_id, release_title, persist=True, source=None, season=None):
    """persist=False keeps the name for this Kodi session only (a release that was prepared, not played)."""
    record = _record(release_title, source, season)
    g.set_runtime_setting(_RUNTIME_KEY.format(show_id), record)
    if persist:
        _save(show_id, record)


def forget(show_id):
    g.clear_runtime_setting(_RUNTIME_KEY.format(show_id))
    _save(show_id, "")


def _save(show_id, record):
    try:
        g.CACHE.set(_CACHE_KEY.format(show_id), record, expiration=_EXPIRATION)
    except Exception as e:
        g.log(f"Last release: could not save the name: {e}", "warning")


def pin(show_id, source, season):
    """User-set "always use this release": cache.db only, no runtime mirror, kept for 10 years so it survives
    restarts/updates/rescrapes. A rescrape's forget() does not touch this; unpin() does not touch the last-played
    record."""
    record = _record(source.get("release_title", ""), source, season)
    try:
        g.CACHE.set(_PIN_KEY.format(show_id), record, expiration=_PIN_EXPIRATION)
    except Exception as e:
        g.log(f"Release pin: could not save: {e}", "warning")


def unpin(show_id):
    try:
        g.CACHE.set(_PIN_KEY.format(show_id), "", expiration=_PIN_EXPIRATION)
    except Exception as e:
        g.log(f"Release pin: could not clear: {e}", "warning")


def recall_pin(show_id):
    """The pinned release record, or None when nothing usable is pinned."""
    try:
        value = g.CACHE.get(_PIN_KEY.format(show_id))
        if value == g.CACHE.NOT_CACHED:
            return None
        if isinstance(value, dict) and value.get("title"):
            return value
    except Exception as e:
        g.log(f"Release pin: could not read: {e}", "warning")
    return None
