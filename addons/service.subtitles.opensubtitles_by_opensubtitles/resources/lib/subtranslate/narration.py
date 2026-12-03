# -*- coding: utf-8 -*-
"""Voice-over (branch feature/lektor, step 3): which subtitle lines are read, when they are prepared, when they are
played. No Kodi import here (tested without Kodi); kodi/voiceover.py runs it during playback.

Step 3: the lines are synthesized ahead of the position (``ahead`` minutes), one at a time in the order of the
video, and kept in a cache (one WAV per line, named after the service, voice, speed and text): watching again or
seeking back costs nothing. Playback here is basic (a line is played when its time comes, skipped when more than
``LATE_MS`` late); step 4 refines it (pauses, seeks, long lines).
"""
import hashlib
import re

from . import sdh, segments

LATE_MS = 800  # a line not started within this delay is skipped (it would be heard over the next ones)
EARLY_MS = 500  # lines starting this much before the position are still prepared (just seeked there)
LEAD_MS = 200  # 0.3.2 (user: the voice slightly late): a line is started this much before its time
URGENT_MS = 20000  # lines starting within this delay are prepared at full speed, later ones paced

_ASS_TAG_RE = re.compile(r"\{\\[^}]*\}")
_DASH_RE = re.compile(r"^\s*[-‐-―]\s*")
_SPACES_RE = re.compile(r"\s+")
_LETTER_RE = re.compile(r"\w", re.UNICODE)
_MUSIC = ("\u266a", "\u266b", "\u266c")  # song lyrics: not read


class Line(object):
    __slots__ = ("start", "end", "text")

    def __init__(self, start, end, text):
        self.start = start
        self.end = end
        self.text = text

    def __repr__(self):
        return "Line(%d, %d, %r)" % (self.start, self.end, self.text)

    def __eq__(self, other):
        return isinstance(other, Line) and (self.start, self.end, self.text) == (other.start, other.end, other.text)


def spoken_text(text):
    """The words of a subtitle as they are read: no tags, no notes for the hearing impaired, no dialogue dashes,
    one line. Empty when nothing is left to say."""
    text = _ASS_TAG_RE.sub("", text or "")
    if any(note in text for note in _MUSIC):
        return ""
    text = sdh.clean_text(segments.strip_tags(text))
    parts = [_DASH_RE.sub("", part) for part in text.split("\n")]
    text = _SPACES_RE.sub(" ", " ".join(p for p in parts if p.strip())).strip()
    return text if _LETTER_RE.search(text) else ""


def lines_from(cues, untranslated=None):
    """The lines to read from subtitle cues. ``untranslated``: {start ms: spoken text of the original} of a
    translation still running: a cue still in the original (not translated yet) is not read."""
    lines = []
    for cue in cues:
        text = spoken_text(cue.text)
        if not text:
            continue
        if untranslated and untranslated.get(cue.start) == text:
            continue
        lines.append(Line(cue.start, cue.end, text))
    lines.sort(key=lambda line: line.start)
    return lines


def originals(cues):
    """{start ms: spoken text} of the cues of a source subtitle (for ``lines_from``)."""
    return {cue.start: spoken_text(cue.text) for cue in cues}


def cache_name(service, voice, rate, text):
    """File name of a synthesized line: the same words with the same voice are synthesized once."""
    key = "%s|%s|%.2f|%s" % (service, voice, rate, text)
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:24] + ".wav"


def to_prepare(lines, position_ms, ahead_ms, ready):
    """The lines to synthesize now, in the order of the video: from the position to ``ahead_ms`` after it, not
    ready yet (``ready``: a set of texts already synthesized)."""
    low, high = position_ms - EARLY_MS, position_ms + ahead_ms
    return [line for line in lines if low <= line.start <= high and line.text not in ready]


def due(lines, position_ms, played, late_ms=LATE_MS, lead_ms=LEAD_MS):
    """The line to play now: starting within ``lead_ms`` or started at most ``late_ms`` ago, not played yet
    (``played``: set of starts). Returns (line, skipped): the lines that were missed (more than ``late_ms`` late)
    are reported once."""
    skipped = []
    found = None
    for line in lines:
        if line.start - lead_ms > position_ms:
            break
        if line.start in played:
            continue
        if position_ms - line.start <= late_ms:
            found = found or line
        elif line.start >= position_ms - 10000:  # missed just now (not a whole part jumped over)
            skipped.append(line)
            played.add(line.start)
    return found, skipped


def after_jump(played, position_ms):
    """A seek: the lines after the new position can be played again."""
    return {start for start in played if start < position_ms}


class RateGate(object):
    """At most ``per_minute`` requests in any 60 seconds (VoiceOver 0.3.3: 40, below the services' limits even
    when the voice-over starts and prepares the first lines quickly)."""

    def __init__(self, per_minute=40):
        self.per_minute = per_minute
        self.times = []

    def wait(self, now):
        """Seconds to wait before the next request."""
        self.times = [t for t in self.times if now - t < 60.0]
        if len(self.times) < self.per_minute:
            return 0.0
        return max(0.0, 60.0 - (now - self.times[0]))

    def note(self, now):
        self.times.append(now)


# -- step 4: timing (VoiceOver 0.4.0) -----------------------------------------------------------------------------
SLOT_MARGIN_MS = 150  # a line should end this much before the next one starts
LAST_SLOT_EXTRA_MS = 800  # the last line (or one before a long silence) may run this much after its cue
MIN_SLOT_MS = 600
MAX_SPEEDUP = 1.5  # a long line is read at most 1.5 times faster than the chosen speed (default; setting 0.41.2)
SPEEDUP_STEP = 0.1  # speed-ups are rounded up to 0.1 (fewer versions of a line in the cache)
CHARS_PER_SECOND = 14.0  # first estimate of a voice at normal speed, then learnt from the lines synthesized
WAIT_BUSY_MS = 400  # a line due while the previous one ends within this delay waits for it; later: skipped
CHAIN_LAG_MS = 5000  # 0.5.1 "chain the lines": a line waits for the previous one up to this much late, then skipped


def wav_duration_ms(data):
    """Duration of a WAV file (bytes), 0 when it cannot be read."""
    import struct

    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return 0
    pos, byte_rate = 12, 0
    while pos + 8 <= len(data):
        chunk, size = data[pos:pos + 4], struct.unpack("<I", data[pos + 4:pos + 8])[0]
        if chunk == b"fmt " and pos + 20 <= len(data):
            byte_rate = struct.unpack("<I", data[pos + 16:pos + 20])[0]
        elif chunk == b"data":
            size = min(size, len(data) - pos - 8)  # streamed WAVs may announce a wrong size
            return int(size * 1000 / byte_rate) if byte_rate else 0
        pos += 8 + size + (size & 1)
    return 0


class Pace(object):
    """Characters read per second by the voice at normal speed, learnt from the durations of its lines."""

    def __init__(self, cps=CHARS_PER_SECOND):
        self.cps = cps
        self.samples = 0

    def learn(self, chars, duration_ms, rate):
        if chars < 8 or duration_ms < 300 or rate <= 0:
            return
        measured = chars / (duration_ms / 1000.0) / rate
        weight = 1.0 / min(self.samples + 1, 10)
        self.cps += (measured - self.cps) * weight
        self.samples += 1

    def duration_ms(self, chars, rate):
        return int(1000.0 * chars / (self.cps * rate))


def slot_ms(lines, index):
    """Time a line has before the next one starts (or a little after its own end when it is the last)."""
    line = lines[index]
    if index + 1 < len(lines):
        slot = lines[index + 1].start - line.start - SLOT_MARGIN_MS
    else:
        slot = line.end - line.start + LAST_SLOT_EXTRA_MS
    return max(MIN_SLOT_MS, slot)


def speedup(chars, slot, pace, rate, maximum=MAX_SPEEDUP):
    """How much faster than ``rate`` a line must be read to fit its slot: 1.0, else up to ``maximum`` (the setting
    "Maximum speed-up", 0.41.2), in steps."""
    needed = pace.duration_ms(chars, rate)
    if needed <= slot:
        return 1.0
    factor = min(maximum, needed / float(slot))
    steps = int(factor / SPEEDUP_STEP + 0.999)
    return min(maximum, round(steps * SPEEDUP_STEP, 2))


def index_of(lines, line):
    """Position of ``line`` in ``lines`` (sorted by start)."""
    import bisect

    starts = [l.start for l in lines]
    i = bisect.bisect_left(starts, line.start)
    while i < len(lines) and lines[i] is not line and lines[i] != line:
        i += 1
    return min(i, len(lines) - 1)
