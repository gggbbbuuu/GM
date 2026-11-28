# -*- coding: utf-8 -*-
"""Read ASS/SSA and WebVTT subtitles as SRT cues.

Translation always works on SRT: other formats are converted when they are
read (``to_srt``). What SRT can carry is kept: italics, bold, underline,
line breaks and the "top of the screen" position (``{\\an8}``). ASS styles,
colours and effects are dropped; ASS drawings (vector shapes) are skipped.
"""
import re

from . import subtitle
from .subtitle import Cue, SubtitleError

EXTENSIONS = (".srt", ".ass", ".ssa", ".vtt")


def detect(text):
    """``"srt"``, ``"ass"`` or ``"vtt"``."""
    head = text.lstrip("﻿ \t\r\n")[:4000]
    if head.startswith("WEBVTT"):
        return "vtt"
    low = head.lower()
    if low.startswith("[script info]") or re.search(r"^\s*\[(v4\+? styles|events)\]", low, re.M):
        return "ass"
    if re.search(r"^dialogue:\s*", low, re.M) and "-->" not in head:
        return "ass"
    return "srt"


def parse_any(text):
    """Cues of a subtitle in any supported format (raises SubtitleError)."""
    kind = detect(text)
    if kind == "ass":
        return parse_ass(text)
    if kind == "vtt":
        return parse_vtt(text)
    return subtitle.parse_srt(text)


def to_srt(text):
    """SRT text of a subtitle in any supported format (SRT is returned unchanged)."""
    kind = detect(text)
    if kind == "srt":
        return text
    return subtitle.compose_srt(parse_ass(text) if kind == "ass" else parse_vtt(text))


def decode(data):
    """``(srt_text, encoding)`` of raw subtitle bytes in any supported format."""
    from . import encoding

    text, enc = encoding.decode(data)
    return to_srt(text), enc


# -- shared -------------------------------------------------------------------
def _close_tags(text):
    """Close the <i>/<b>/<u> tags left open (ASS overrides need not be closed)."""
    for tag in ("i", "b", "u"):
        balance = len(re.findall(r"<%s>" % tag, text)) - len(re.findall(r"</%s>" % tag, text))
        if balance > 0:
            text += "</%s>" % tag * balance
        # Remove a closing tag that was never opened.
        while text.count("</%s>" % tag) > text.count("<%s>" % tag):
            text = text.replace("</%s>" % tag, "", 1)
    return text


def _clean_lines(text):
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n")]
    return "\n".join(line for line in lines if line)


def _number(cues):
    cues.sort(key=lambda c: (c.start, c.end))
    for i, cue in enumerate(cues, 1):
        cue.index = i
    if not cues:
        raise SubtitleError("No subtitle cue found")
    return cues


# -- ASS / SSA ----------------------------------------------------------------
_ASS_TIME = re.compile(r"^\s*(\d+):(\d{1,2}):(\d{1,2})(?:[.,](\d{1,3}))?\s*$")
_OVERRIDE = re.compile(r"\{([^}]*)\}")
_TOP_ALIGN = re.compile(r"\\an([789])|\\a([5679]|1[01])(?![0-9])")
_DRAWING = re.compile(r"\\p[1-9]")
_TOGGLE = re.compile(r"\\([ibu])(\d+)")


def _ass_ms(value):
    m = _ASS_TIME.match(value)
    if not m:
        raise ValueError(value)
    h, mi, s, frac = m.groups()
    frac = frac or "0"
    ms = int(frac) * 10 if len(frac) == 2 else int(frac.ljust(3, "0")[:3])
    return ((int(h) * 60 + int(mi)) * 60 + int(s)) * 1000 + ms


def _ass_text(raw):
    """SRT text of an ASS event text, or None for a drawing."""
    top = False
    out = []
    pos = 0
    for m in _OVERRIDE.finditer(raw):
        out.append(raw[pos:m.start()])
        pos = m.end()
        block = m.group(1)
        if _DRAWING.search(block):
            return None
        if _TOP_ALIGN.search(block):
            top = True
        for tag, value in _TOGGLE.findall(block):
            value = int(value)
            on = value >= 600 if (tag == "b" and value > 1) else value == 1
            out.append("<%s>" % tag if on else "</%s>" % tag)
    out.append(raw[pos:])
    text = "".join(out).replace("\\N", "\n").replace("\\n", "\n").replace("\\h", " ")
    text = _close_tags(_clean_lines(text))
    if not re.sub(r"</?[ibu]>", "", text).strip():
        return ""
    return ("{\\an8}" + text) if top else text


def parse_ass(text):
    text = text.lstrip("﻿").replace("\r\n", "\n").replace("\r", "\n")
    fields = ["layer", "start", "end", "style", "name", "marginl", "marginr", "marginv", "effect", "text"]
    in_events = False
    events = []
    for line in text.split("\n"):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_events = stripped.lower() == "[events]"
            continue
        if not in_events:
            continue
        key, _, value = stripped.partition(":")
        key = key.strip().lower()
        if key == "format":
            fields = [f.strip().lower() for f in value.split(",")]
        elif key == "dialogue":
            parts = value.lstrip().split(",", len(fields) - 1)
            if len(parts) < len(fields):
                continue
            event = dict(zip(fields, parts))
            try:
                start, end = _ass_ms(event.get("start", "")), _ass_ms(event.get("end", ""))
            except ValueError:
                continue
            body = _ass_text(event.get("text", ""))
            if body and end > start:
                events.append(Cue(0, start, end, body))
    # Lines shown together (same times) become one cue.
    merged = {}
    order = []
    for cue in events:
        top = cue.text.startswith("{\\an8}")
        key = (cue.start, cue.end, top)
        if key in merged:
            line = cue.text[6:] if top else cue.text
            if line not in merged[key].text.split("\n"):
                merged[key].text += "\n" + line
        else:
            merged[key] = cue
            order.append(cue)
    if not order:
        raise SubtitleError("No dialogue found in the ASS/SSA file")
    return _number(order)


# -- WebVTT -------------------------------------------------------------------
_VTT_TIME = re.compile(
    r"^\s*((?:\d+:)?\d{1,2}:\d{1,2}[.,]\d{1,3})\s*-->\s*((?:\d+:)?\d{1,2}:\d{1,2}[.,]\d{1,3})(.*)$")
_VTT_ENTITIES = (("&lt;", "<"), ("&gt;", ">"), ("&nbsp;", " "), ("&lrm;", ""), ("&rlm;", ""), ("&amp;", "&"))


def _vtt_ms(value):
    parts = value.replace(",", ".").split(":")
    if len(parts) == 2:
        parts.insert(0, "0")
    h, m, rest = parts
    s, _, frac = rest.partition(".")
    return ((int(h) * 60 + int(m)) * 60 + int(s)) * 1000 + int(frac.ljust(3, "0")[:3])


def _vtt_top(settings):
    m = re.search(r"(?:^|\s)line:(-?\d+(?:\.\d+)?)(%?)", settings)
    if not m:
        return False
    value = float(m.group(1))
    return value < 50 if m.group(2) else value >= 0


def _vtt_text(lines):
    text = "\n".join(lines)
    text = re.sub(r"<rt>.*?</rt>", "", text, flags=re.S)  # ruby annotations
    text = re.sub(r"</?(?:c|v|lang|ruby|rt)(?:[.\s][^>]*)?>", "", text)
    text = re.sub(r"<\d[\d:.]*>", "", text)  # karaoke timestamps
    text = re.sub(r"<([ibu])(?:\.[^>]*)?>", r"<\1>", text)
    for entity, char in _VTT_ENTITIES:
        text = text.replace(entity, char)
    return _close_tags(_clean_lines(text))


def parse_vtt(text):
    text = text.lstrip("﻿").replace("\r\n", "\n").replace("\r", "\n")
    cues = []
    for block in re.split(r"\n\s*\n", text):
        lines = [line for line in block.split("\n") if line.strip()]
        if not lines or lines[0].startswith(("WEBVTT", "NOTE", "STYLE", "REGION")):
            continue
        for i, line in enumerate(lines[:2]):
            m = _VTT_TIME.match(line)
            if m:
                try:
                    start, end = _vtt_ms(m.group(1)), _vtt_ms(m.group(2))
                except ValueError:
                    break
                body = _vtt_text(lines[i + 1:])
                if body and end > start:
                    cues.append(Cue(0, start, end, ("{\\an8}" + body) if _vtt_top(m.group(3)) else body))
                break
    if not cues:
        raise SubtitleError("No cue found in the WebVTT file")
    return _number(cues)
