# -*- coding: utf-8 -*-
"""Remove hearing-impaired annotations (SDH) from subtitles.

- sound descriptions in brackets or parentheses: ``[DOOR SLAMS]``, ``(laughs)``;
- speaker labels in capitals at the start of a line: ``JOHN: Hello`` -> ``Hello``;
- lines (and cues) left empty afterwards.
Music notes (``♪``) and ASS positioning tags such as ``{\\an8}`` are kept.
"""
import re

from .subtitle import Cue

_BRACKETS_RE = re.compile(r"\[[^\]]*\]|\([^)]*\)")
_SPEAKER_RE = re.compile(r"^((?:\s*(?:<[^>]+>|\{\\[^}]*\}))*\s*[-‐-―]?\s*)"
                         r"[A-Z][A-Z0-9 .'&-]{1,24}:\s*(?=\S)")
_TAG_RE = re.compile(r"<[^>]+>|\{\\[^}]*\}")
_DASH_ONLY_RE = re.compile(r"^\s*[-‐-―]?\s*$")


def _has_content(line):
    return not _DASH_ONLY_RE.match(_TAG_RE.sub("", line))


def clean_text(text):
    lines = []
    for line in text.split("\n"):
        line = _BRACKETS_RE.sub("", line)
        line = _SPEAKER_RE.sub(r"\1", line)
        line = re.sub(r"\s{2,}", " ", line).rstrip()
        if _has_content(line):
            lines.append(line)
    if len(lines) == 1:
        # A lone remaining speaker of a dialogue does not need its dash.
        lines[0] = re.sub(r"^(\s*(?:<[^>]+>|\{\\[^}]*\})*\s*)[-‐-―]\s*", r"\1", lines[0])
    return "\n".join(line.strip() for line in lines)


def clean(cues):
    """New list of cues without annotations; empty cues are removed."""
    result = []
    for cue in cues:
        text = clean_text(cue.text)
        if _TAG_RE.sub("", text).strip():
            result.append(Cue(len(result) + 1, cue.start, cue.end, text))
    return result
