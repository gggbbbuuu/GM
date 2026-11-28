# -*- coding: utf-8 -*-
"""Pair two existing subtitles in different languages (bilingual without translation).

Two subtitles of the same video often have different timings:
- a constant offset (different intro, release...);
- a drift: one made for 25 fps, the other for 23.976 fps (the gap grows);
- a different splitting of the lines.

``estimate`` compares the start times of the lines (no audio needed) and finds
the speed ratio and the offset that make them match, with a score: the share of
lines of the reference that start at the same time (+/- 0.3 s) as a line of the
other subtitle. ``pair`` then gives, for each line of the reference, the text of
the other subtitle shown at the same time.
"""
import bisect

from .subtitle import Cue

TOLERANCE = 300  # ms: two lines "start at the same time"
MAX_OFFSET = 30000  # ms: larger offsets are not searched
GOOD = 0.85  # score of a pair synchronised as is
USABLE = 0.6  # minimum score of a usable pair
# Speed ratios between common frame rates (other / reference).
RATIOS = (1.0, 25 / 23.976, 23.976 / 25, 24 / 23.976, 23.976 / 24, 25 / 24, 24 / 25)
SAMPLE = 400  # lines of the reference used to estimate (spread over the whole file)


class Alignment(object):
    """How to put the other subtitle on the reference's timing: ``t' = t * ratio + offset``."""

    def __init__(self, ratio=1.0, offset=0, score=0.0):
        self.ratio = ratio
        self.offset = int(round(offset))
        self.score = score

    @property
    def shifted(self):
        """True when the other subtitle had to be moved (offset or speed)."""
        return abs(self.offset) >= 100 or abs(self.ratio - 1.0) > 1e-4

    @property
    def usable(self):
        return self.score >= USABLE

    def apply(self, ms):
        return int(round(ms * self.ratio + self.offset))

    def __repr__(self):
        return "Alignment(ratio=%.5f, offset=%d ms, score=%.2f)" % (self.ratio, self.offset, self.score)


def _starts(cues):
    return sorted(c.start for c in cues)


def _sample(values):
    if len(values) <= SAMPLE:
        return values
    step = len(values) / float(SAMPLE)
    return [values[int(i * step)] for i in range(SAMPLE)]


def score(reference, other, ratio=1.0, offset=0, tolerance=TOLERANCE):
    """Share of the reference lines with a line of ``other`` starting at the same time."""
    ref = _starts(reference)
    moved = sorted(int(round(s * ratio + offset)) for s in _starts(other))
    if not ref or not moved:
        return 0.0
    hits = 0
    for start in ref:
        i = bisect.bisect_left(moved, start - tolerance)
        if i < len(moved) and moved[i] <= start + tolerance:
            hits += 1
    return hits / float(len(ref))


def estimate(reference, other):
    """Best ``Alignment`` of ``other`` on ``reference`` (speed ratio, offset, score)."""
    ref = _sample(_starts(reference))
    raw = _starts(other)
    best = Alignment(1.0, 0, score(reference, other))
    if not ref or not raw:
        return best
    for ratio in RATIOS:
        moved = [s * ratio for s in raw]
        # Every plausible offset between a reference line and a nearby line of the other subtitle,
        # grouped by 100 ms: the right offset is the one most lines agree on.
        votes = {}
        for start in ref:
            lo = bisect.bisect_left(moved, start - MAX_OFFSET)
            hi = bisect.bisect_right(moved, start + MAX_OFFSET)
            for value in moved[lo:hi]:
                key = int(round((start - value) / 100.0))
                votes[key] = votes.get(key, 0) + 1
        if not votes:
            continue
        for key, _ in sorted(votes.items(), key=lambda kv: -kv[1])[:3]:
            # Refine: median of the differences close to this offset.
            diffs = []
            for start in ref:
                i = bisect.bisect_left(moved, start - key * 100 - 200)
                if i < len(moved) and moved[i] <= start - key * 100 + 200:
                    diffs.append(start - moved[i])
            offset = sorted(diffs)[len(diffs) // 2] if diffs else key * 100
            candidate = Alignment(ratio, offset, score(reference, other, ratio, offset))
            if candidate.score > best.score + 0.02 or (
                    abs(candidate.score - best.score) <= 0.02 and not candidate.shifted and best.shifted):
                best = candidate
    return best


def pair(reference, other, alignment=None):
    """Cues of ``other`` matching each cue of ``reference`` one to one (same times as the reference).

    A line of ``other`` goes with the reference line it overlaps most; lines shown
    across two reference lines are given to both. Reference lines without any
    match get an empty text (only the reference is then displayed).
    """
    alignment = alignment or Alignment()
    moved = sorted((alignment.apply(c.start), alignment.apply(c.end), c.text) for c in other)
    starts = [m[0] for m in moved]
    result = []
    for cue in reference:
        texts = []
        i = max(0, bisect.bisect_left(starts, cue.start - MAX_OFFSET))
        for start, end, text in moved[i:]:
            if start >= cue.end:
                break
            overlap = min(end, cue.end) - max(start, cue.start)
            shortest = max(1, min(end - start, cue.end - cue.start))
            if overlap > 0 and overlap >= 0.3 * shortest and text not in texts:
                texts.append(text)
        result.append(Cue(cue.index, cue.start, cue.end, "\n".join(texts)))
    return result
