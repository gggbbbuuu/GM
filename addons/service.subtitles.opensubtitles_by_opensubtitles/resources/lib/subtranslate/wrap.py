# -*- coding: utf-8 -*-
"""Balanced line wrapping for subtitles."""


def _width(words, i, j):
    return sum(len(w) for w in words[i:j]) + (j - i - 1)


def _balanced(words, lines):
    """Split ``words`` into ``lines`` lines minimizing the longest one."""
    n = len(words)
    inf = float("inf")
    # best[k][i]: minimal max width when words[i:] are put on k lines.
    best = [[inf] * (n + 1) for _ in range(lines + 1)]
    cut = [[n] * (n + 1) for _ in range(lines + 1)]
    best[0][n] = 0
    for k in range(1, lines + 1):
        for i in range(n - 1, -1, -1):
            for j in range(i + 1, n + 1):
                rest = best[k - 1][j]
                if rest == inf:
                    continue
                cost = max(_width(words, i, j), rest)
                # At equal cost "<=" keeps the largest j, i.e. a longer top line.
                if cost <= best[k][i]:
                    best[k][i] = cost
                    cut[k][i] = j
    result = []
    i = 0
    for k in range(lines, 0, -1):
        j = cut[k][i]
        result.append(" ".join(words[i:j]))
        i = j
    return [line for line in result if line]


def wrap(text, max_length=42, max_lines=2):
    """Wrap ``text`` on as few balanced lines as possible.

    Uses ``max_lines`` lines at most unless the text could not fit, in which
    case more lines are used rather than truncating anything.
    """
    text = " ".join(text.split())
    if len(text) <= max_length:
        return text
    words = text.split(" ")
    if len(words) == 1:
        return text
    needed = -(-len(text) // max_length)  # ceil
    if needed <= max_lines or len(text) <= max_lines * max_length * 1.2:
        # Slightly long lines read better than an extra line.
        lines = min(max(needed, 2), max_lines)
    else:
        lines = needed
    lines = max(1, min(lines, len(words)))
    return "\n".join(_balanced(words, lines))
