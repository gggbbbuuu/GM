# -*- coding: utf-8 -*-
"""SRT parsing and writing."""
import re

_TIME_RE = re.compile(
    r"^\s*(\d+):(\d{1,2}):(\d{1,2})(?:[,.:](\d{1,3}))?\s*-->\s*"
    r"(\d+):(\d{1,2}):(\d{1,2})(?:[,.:](\d{1,3}))?"
)
_INDEX_RE = re.compile(r"^\s*\d+\s*$")


class Cue(object):
    __slots__ = ("index", "start", "end", "text")

    def __init__(self, index, start, end, text):
        self.index = index
        self.start = start  # milliseconds
        self.end = end  # milliseconds
        self.text = text

    def __repr__(self):
        return "Cue(%d, %d, %d, %r)" % (self.index, self.start, self.end, self.text)

    def __eq__(self, other):
        return isinstance(other, Cue) and (
            self.index, self.start, self.end, self.text
        ) == (other.index, other.start, other.end, other.text)


class SubtitleError(ValueError):
    pass


def _ms(h, m, s, frac):
    frac = (frac or "0").ljust(3, "0")[:3]
    return ((int(h) * 60 + int(m)) * 60 + int(s)) * 1000 + int(frac)


def format_time(ms):
    ms = max(0, int(ms))
    h, rem = divmod(ms, 3600000)
    m, rem = divmod(rem, 60000)
    s, ms = divmod(rem, 1000)
    return "%02d:%02d:%02d,%03d" % (h, m, s, ms)


def parse_srt(text):
    """Parse SRT text into a list of cues.

    Tolerant to missing indexes, ``.`` instead of ``,`` in timecodes, Windows
    newlines, a BOM and stray blank lines. Raises SubtitleError when no cue
    is found.
    """
    text = text.lstrip("﻿").replace("\r\n", "\n").replace("\r", "\n")
    cues = []
    current = None
    buffer = []

    def flush(followed_by_cue):
        lines = list(buffer)
        # Drop the trailing index line belonging to the next cue.
        while lines and not lines[-1].strip():
            lines.pop()
        if followed_by_cue and lines and _INDEX_RE.match(lines[-1]) and (
            len(lines) == 1 or not lines[-2].strip()
        ):
            lines.pop()
        body = "\n".join(line.rstrip() for line in lines if line.strip())
        return body

    for line in text.split("\n"):
        match = _TIME_RE.match(line)
        if match:
            if current is not None:
                current.text = flush(True)
                cues.append(current)
            g = match.groups()
            current = Cue(len(cues) + 1, _ms(*g[0:4]), _ms(*g[4:8]), "")
            buffer = []
        elif current is not None:
            buffer.append(line)
    if current is not None:
        current.text = flush(False)
        cues.append(current)
    if not cues:
        raise SubtitleError("No subtitle cue found (not an SRT file?)")
    return cues


def compose_srt(cues):
    """Serialize cues to SRT text (renumbered from 1, LF newlines)."""
    out = []
    for i, cue in enumerate(cues, 1):
        out.append("%d\n%s --> %s\n%s\n" % (i, format_time(cue.start), format_time(cue.end), cue.text))
    return "\n".join(out)
