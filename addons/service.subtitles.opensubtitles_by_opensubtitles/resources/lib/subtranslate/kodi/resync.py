# -*- coding: utf-8 -*-
"""Subtitles put in sync with the video (0.39.2~beta8, user request).

- ``align``: a text subtitle track inside the video file is in sync by nature, whatever its language. A
  downloaded subtitle is aligned on it with ``sync.estimate`` (the start times of the lines only: it works
  between two languages), shift and speed, before it is shown or translated.
- ``ear``: synchronised by ear. The user presses OK when a line is heard; one point gives the shift, two points
  far enough apart the speed too.
"""
import json
import logging

from .. import sync
from ..subtitle import Cue
from . import ADDON_ID, finder
from .common import home_window, read_text

log = logging.getLogger("subtranslate")

REFERENCE_PROPERTY = "%s.reftrack." % ADDON_ID  # the track read for a video, kept for the Kodi session
EAR_REACTION_MS = 300  # the time to press OK once the line is heard (0.39.2~beta12: a setting, measured)
EAR_RECOGNITION_MS = 150  # a line takes a little longer to recognise than a beep
EAR_MIN_SPAN_MS = 60 * 1000  # two points closer: the shift only (beta15: the 2nd point comes after a set delay)
EAR_RATIOS = (0.9, 1.1)  # speeds beyond: a wrong point, the shift only


def allowed(settings, video):
    mode = getattr(settings, "sync_video_track", "local")
    if not video or mode == "off":
        return False
    return mode == "always" or not (finder.is_stream(video) or video.lower().startswith("plugin://"))


def reference(video, should_stop=None):
    """``(track number, cues)`` of the text track of the video with the most lines (not a forced one), or
    None. Read once for the Kodi session."""
    from ..subtitle import parse_srt

    name = REFERENCE_PROPERTY + video
    try:
        known = json.loads(home_window().getProperty(name) or "{}")
    except ValueError:
        known = {}
    if known.get("path"):
        try:
            return known["number"], parse_srt(read_text(known["path"]))
        except Exception:
            pass
    tracks = [t for t in finder.embedded_tracks(video) if not t.forced]
    if not tracks:
        return None
    track = max(tracks, key=lambda t: len(t.entries))
    path, _, _ = finder.extract_embedded(video, track, should_stop=should_stop)
    if not path:
        return None
    home_window().setProperty(name, json.dumps({"number": track.number, "path": path}))
    return track.number, parse_srt(read_text(path))


def align(settings, video, cues, should_stop=None):
    """``(alignment, track number)`` of ``cues`` on a track of the video, or None (not allowed, no text track,
    stopped, or not matched well enough)."""
    if not cues or not allowed(settings, video):
        return None
    try:
        found = reference(video, should_stop)
    except Exception as err:  # stopped, too slow, unreadable
        log.info("Sync on the video: track not read (%s)", err)
        return None
    if not found:
        return None
    number, ref = found
    alignment = sync.estimate(ref, cues)
    log.info("Sync on the video: track %s: %r", number, alignment)
    return (alignment, number) if alignment.usable else None


INDEX_MIN_LINES = 40  # fewer lines in the index of a track: not a reference for a whole video
_index_cache = {}  # video -> (track number, cues): the index read once per video (in this process)


def index_allowed(settings, video):
    """2026-12-16 (user request): the index of a track is a few requests, read for the list of tracks anyway: used
    for streams too, unless the sync on the video is off."""
    mode = getattr(settings, "sync_video_track", "local")
    return bool(video) and mode != "off" and not video.lower().startswith("plugin://")


def index_reference(video):
    """``(track number, cues)``: the start times of the lines of the text track of the video with the most lines
    (not a forced one), from the index of the file only; None when there is none."""
    from .. import embedded

    if video in _index_cache:
        return _index_cache[video]
    found = None
    tracks = [t for t in finder.embedded_tracks(video) if not t.forced and len(t.entries) >= INDEX_MIN_LINES]
    if tracks:
        track = max(tracks, key=lambda t: len(t.entries))
        cues = embedded.index_cues(track)
        if len(cues) >= INDEX_MIN_LINES:
            found = (track.number, cues)
    _index_cache.clear()
    _index_cache[video] = found
    return found


def align_index(settings, video, cues):
    """``(alignment, track number)`` of ``cues`` on the index of a track of the video (the whole video: a shift,
    a speed or a scene more or less is seen), or None. For a stream, where the track itself is not read."""
    if not cues or not index_allowed(settings, video):
        return None
    try:
        found = index_reference(video)
    except Exception as err:  # noqa: BLE001 - unreadable, stopped
        log.info("Sync on the index of the video: not read (%s)", err)
        return None
    if not found:
        return None
    number, ref = found
    alignment = sync.estimate(ref, cues)
    log.info("Sync on the index of track %s: %r", number, alignment)
    return (alignment, number) if alignment.usable else None


def _moved(items, alignment):
    """``(start, end)`` of each item moved: the start follows the shift and the speed, the time on screen stays the
    same (0.39.2~beta16, user request), shortened only if it would now run into the next one."""
    starts = [alignment.apply(item.start) for item in items]
    order = sorted(range(len(items)), key=lambda i: starts[i])
    ends = {}
    for rank, i in enumerate(order):
        end = starts[i] + max(0, items[i].end - items[i].start)
        if rank + 1 < len(order):
            following = starts[order[rank + 1]]
            if items[i].end <= items[order[rank + 1]].start and end > following:  # did not overlap before
                end = max(starts[i] + 1, following - 1)
        ends[i] = end
    return [(starts[i], ends[i]) for i in range(len(items))]


def apply(cues, alignment):
    return [Cue(c.index, start, end, c.text) for c, (start, end) in zip(cues, _moved(cues, alignment))]


def apply_cards(cards, alignment):
    from ..context_cards import Card

    cards = list(cards or [])
    return [Card(start, end, c.quote, c.text, c.kind, c.importance, c.detail)
            for c, (start, end) in zip(cards, _moved(cards, alignment))]


def reaction_from(samples):
    """The reaction time to keep from the beeps answered (seconds): their median plus the time to recognise a
    line, in ms; None with fewer than 3 answers."""
    good = sorted(s for s in samples if 0.08 <= s <= 1.5)
    if len(good) < 3:
        return None
    middle = good[len(good) // 2] if len(good) % 2 else (good[len(good) // 2 - 1] + good[len(good) // 2]) / 2.0
    return max(0, min(1000, int(round(middle * 1000)) + EAR_RECOGNITION_MS))


def ear_alignment(points):
    """Alignment from the points ``[(time in the subtitle, time heard)]`` (the last ones): two far enough apart
    give the speed and the shift, else the shift of the last one."""
    return ear_outcome(points)[0]


EAR_SAME_PACE = 0.002  # 0.2 %: under this, the two points keep the same pace (no speed to correct)


def ear_outcome(points):
    """``(alignment, speed)``. 0.40.5~beta3 (user request: say whether the speed was adjusted): ``speed`` is
    "corrected", "same" (both points keep the same pace), "close" (points too close to measure it), "far" (a
    pace too different: another edit of the video, or a misplaced point), or None (one point)."""
    if not points:
        return sync.Alignment(), None
    last = points[-1]
    for first in reversed(points[:-1]):
        span = last[0] - first[0]
        if abs(span) >= EAR_MIN_SPAN_MS:
            ratio = (last[1] - first[1]) / float(span)
            if EAR_RATIOS[0] < ratio < EAR_RATIOS[1]:
                speed = "same" if abs(ratio - 1.0) < EAR_SAME_PACE else "corrected"
                return sync.Alignment(ratio, first[1] - first[0] * ratio, 1.0), speed
            return sync.Alignment(1.0, last[1] - last[0], 1.0), "far"
    return sync.Alignment(1.0, last[1] - last[0], 1.0), ("close" if len(points) > 1 else None)


EAR_AHEAD_MS = 8000  # 0.39.2~beta9 (user request): the line to hear comes a little later: read it in time
EAR_GAP_MS = 1500  # a line after a silence is easier to catch


def next_line(cues, alignment, position_ms, ahead_ms=EAR_AHEAD_MS, within_ms=180000):
    """The line to hear: at least ``ahead_ms`` after the position (within ``within_ms``), with words; the first
    one after a silence of ``EAR_GAP_MS`` when there is one, else the first one."""
    from ..context_cards import plain

    ordered = sorted(cues, key=lambda c: c.start)
    first = None
    for i, cue in enumerate(ordered):
        shown = alignment.apply(cue.start)
        if shown < position_ms + ahead_ms or len(plain(cue.text)) < 6:
            continue
        if shown > position_ms + within_ms:
            break
        if first is None:
            first = cue
        if i == 0 or cue.start - ordered[i - 1].end >= EAR_GAP_MS:
            return cue
    return first
