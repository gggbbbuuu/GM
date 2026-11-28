# -*- coding: utf-8 -*-
"""Turn cues into translatable segments and back.

A cue is split into one segment per speaker for dialogue cues (lines starting
with a dash), otherwise its lines are joined into a single sentence so that
the translation engine sees the whole sentence.

Formatting is kept outside the text sent for translation:
- leading ASS override tags such as ``{\\an8}`` (positioning);
- tags wrapping a whole segment, e.g. ``<i>...</i>`` or ``<font color=..>``;
- dialogue dashes.
Tags in the middle of a sentence are dropped (engines tend to mangle them).
"""
import re

from . import wrap

_FORMAT_TAG = r"</?(?:i|b|u|s|font)(?:\s[^>]*)?>"
_ASS_TAG = r"\{\\[^}]*\}"
_ANY_TAG_RE = re.compile("(?:%s|%s)" % (_FORMAT_TAG, _ASS_TAG), re.I)
_LEADING_TAGS_RE = re.compile(r"^(?:\s*(?:%s|%s))+" % (_FORMAT_TAG, _ASS_TAG), re.I)
_TRAILING_TAGS_RE = re.compile(r"(?:(?:%s|%s)\s*)+$" % (_FORMAT_TAG, _ASS_TAG), re.I)
_DASH_RE = re.compile(r"^(\s*[-‐-―]\s*)")
_LETTER_RE = re.compile(r"[^\W\d_]", re.UNICODE)
_SPACES_RE = re.compile(r"\s+")


class Segment(object):
    __slots__ = ("cue", "text", "prefix", "suffix", "dash", "translate", "translation")

    def __init__(self, cue, text, prefix="", suffix="", dash="", translate=True):
        self.cue = cue  # position of the cue in the list
        self.text = text  # clean text sent to the engine
        self.prefix = prefix
        self.suffix = suffix
        self.dash = dash
        self.translate = translate
        self.translation = None

    def __repr__(self):
        return "Segment(%d, %r)" % (self.cue, self.text)


def strip_tags(text):
    return _ANY_TAG_RE.sub("", text)


def _split_wrapper(text):
    """Return (prefix_tags, inner_text, suffix_tags)."""
    prefix = ""
    suffix = ""
    m = _LEADING_TAGS_RE.match(text)
    if m:
        prefix = m.group(0).strip()
        text = text[m.end():]
    m = _TRAILING_TAGS_RE.search(text)
    if m:
        suffix = m.group(0).strip()
        text = text[:m.start()]
    prefix, suffix = _balance(prefix, suffix)
    return prefix, text, suffix


_TAG_NAME_RE = re.compile(r"<(/?)(i|b|u|s|font)\b[^>]*>", re.I)


def _balance(prefix, suffix):
    """Keep only the wrapping tags that are opened in ``prefix`` *and* closed in ``suffix``.

    ``<i>Hello,</i> there!`` has an opening ``<i>`` at the start but its closing
    tag in the middle (dropped with the other inner tags): keeping the ``<i>``
    alone would turn the whole translated line italic.
    """
    opened = [m.group(2).lower() for m in _TAG_NAME_RE.finditer(prefix) if not m.group(1)]
    closed = [m.group(2).lower() for m in _TAG_NAME_RE.finditer(suffix) if m.group(1)]
    keep = []
    remaining = list(closed)
    for name in opened:
        if name in remaining:
            remaining.remove(name)
            keep.append(name)

    def filter_tags(text, closing):
        allowed = list(keep)
        out = []
        for token in re.split(r"(<[^>]*>|\{\\[^}]*\})", text):
            m = _TAG_NAME_RE.match(token) if token.startswith("<") else None
            if m and bool(m.group(1)) == closing:
                name = m.group(2).lower()
                if name not in allowed:
                    continue
                allowed.remove(name)
            out.append(token)
        return "".join(out).strip()

    return filter_tags(prefix, False), filter_tags(suffix, True)


def _clean(text):
    return _SPACES_RE.sub(" ", strip_tags(text)).strip()


def _is_dialogue(lines):
    if len(lines) < 2:
        return False
    dashed = [bool(_DASH_RE.match(strip_tags(line))) for line in lines]
    # "- Hi.\n- Hello." or "Hi.\n- Hello." (first speaker without dash)
    return all(dashed) or (not dashed[0] and all(dashed[1:]))


def split_cue(position, cue_text):
    """Return the segments of one cue (may be a single non-translatable one)."""
    lines = [line for line in cue_text.split("\n") if line.strip()]
    if not lines:
        return [Segment(position, "", translate=False)]
    if _is_dialogue(lines):
        segments = []
        for line in lines:
            prefix, inner, suffix = _split_wrapper(line)
            dash = ""
            m = _DASH_RE.match(inner)
            if m:
                dash = m.group(1).strip() + " "
                inner = inner[m.end():]
            text = _clean(inner)
            segments.append(Segment(position, text, prefix, suffix, dash, bool(_LETTER_RE.search(text))))
        return segments
    joined = " ".join(line.strip() for line in lines)
    prefix, inner, suffix = _split_wrapper(joined)
    text = _clean(inner)
    return [Segment(position, text, prefix, suffix, "", bool(_LETTER_RE.search(text)))]


def build_segments(cues):
    segments = []
    for position, cue in enumerate(cues):
        segments.extend(split_cue(position, cue.text))
    return segments


def _render(segment, max_line_length, rewrap):
    text = segment.translation if segment.translation is not None else segment.text
    text = (text or "").strip()
    if rewrap and not segment.dash:
        text = wrap.wrap(text, max_line_length)
    return "%s%s%s%s" % (segment.prefix, segment.dash, text, segment.suffix)


def rewrap_cues(cues, max_line_length=42):
    """Cues re-wrapped to ``max_line_length`` (an already translated subtitle: no new translation)."""
    from .subtitle import Cue

    result = []
    for cue in cues:
        parts = split_cue(0, cue.text)
        if not any(p.translate for p in parts):
            result.append(Cue(cue.index, cue.start, cue.end, cue.text))
            continue
        text = "\n".join(_render(p, max_line_length, True) for p in parts)
        result.append(Cue(cue.index, cue.start, cue.end, text))
    return result


def assemble(cues, segments, max_line_length=42, rewrap=True):
    """Rebuild cue texts from translated segments.

    Returns a new list of cues; the input cues are not modified.
    Cues whose segments were not translatable keep their original text.
    """
    from .subtitle import Cue

    by_cue = {}
    for segment in segments:
        by_cue.setdefault(segment.cue, []).append(segment)
    result = []
    for position, cue in enumerate(cues):
        parts = by_cue.get(position, [])
        if not parts or not any(p.translate for p in parts):
            text = cue.text
        else:
            text = "\n".join(_render(p, max_line_length, rewrap) for p in parts)
        result.append(Cue(cue.index, cue.start, cue.end, text))
    return result
