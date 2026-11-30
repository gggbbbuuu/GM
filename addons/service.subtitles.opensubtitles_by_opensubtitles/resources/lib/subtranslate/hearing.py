# -*- coding: utf-8 -*-
"""Subtitles for the hearing impaired in the automatic choices (0.40.9~beta2, user request).

``mode`` (setting "Subtitles for the hearing impaired"): "avoid" (default: taken only when nothing else suits),
"any" (no preference), "prefer" (taken first). The lists of the results window always show everything.
"""
import re

AVOID, ANY, PREFER = "avoid", "any", "prefer"
MODES = (AVOID, ANY, PREFER)
# Names of the tracks of a video for the hearing impaired (what Kodi shows too).
TRACK_WORDS = re.compile(r"(?i)(?<![a-z])(sdh|hi|cc|hoh|hearing|deaf|malentendants?|sourds?|hörgeschädigt\w*|"
                         r"gehörlos\w*|surdos?|niesłysz\w*)(?![a-z])")


def track_is_hi(track):
    return bool(getattr(track, "hearing_impaired", False) or TRACK_WORDS.search(getattr(track, "name", "") or ""))


def result_is_hi(result):
    """An online result (object or the dict kept between the search and the download)."""
    if isinstance(result, dict):
        return bool(result.get("hi"))
    return bool(getattr(result, "hearing_impaired", False))


def _tier(item):
    """1 for an online result of another title (set by the ranking), 0 otherwise (and for a track)."""
    value = item.get("tier") if isinstance(item, dict) else getattr(item, "tier", 0)
    return value if isinstance(value, int) else 0


def order(items, mode, is_hi=result_is_hi):
    """``items`` in the order of ``mode``, otherwise kept (stable). The right title stays first: this preference
    never puts a subtitle of another film before the right one."""
    if mode == AVOID:
        return sorted(items, key=lambda item: (_tier(item), bool(is_hi(item))))
    if mode == PREFER:
        return sorted(items, key=lambda item: (_tier(item), not is_hi(item)))
    return list(items)


def tracks_order(tracks, mode):
    return order(tracks, mode, track_is_hi)


def mode_of(settings):
    mode = getattr(settings, "hi_mode", AVOID)
    return mode if mode in MODES else AVOID
