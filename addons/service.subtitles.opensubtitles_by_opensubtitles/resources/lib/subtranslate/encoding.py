# -*- coding: utf-8 -*-
"""Decode subtitle files whose encoding is unknown."""
import codecs

_BOMS = (
    (codecs.BOM_UTF32_LE, "utf-32"),
    (codecs.BOM_UTF32_BE, "utf-32"),
    (codecs.BOM_UTF8, "utf-8-sig"),
    (codecs.BOM_UTF16_LE, "utf-16"),
    (codecs.BOM_UTF16_BE, "utf-16"),
)


def _cyrillic_ratio(text):
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return 0.0
    return sum(1 for c in letters if "Ѐ" <= c <= "ӿ") / float(len(letters))


def _greek_ratio(text):
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return 0.0
    return sum(1 for c in letters if "Ͱ" <= c <= "Ͽ") / float(len(letters))


# Windows-1251 (Cyrillic) and Windows-1253 / ISO-8859-7 (Greek) use the same byte range: a Greek file read
# as Windows-1251 is "all Cyrillic". The frequent short words of each language tell them apart (0.40.0).
_GREEK_WORDS = frozenset(u"\u03bf \u03b7 \u03c4\u03bf \u03c4\u03b1 \u03bd\u03b1 \u03ba\u03b1\u03b9 \u03b4\u03b5\u03bd \u03c4\u03bf\u03c5 \u03c4\u03b7\u03bd \u03bc\u03b5 \u03b8\u03b1 "
                         u"\u03c3\u03b5 \u03c4\u03b7\u03c2 \u03b1\u03c0\u03bf \u03b1\u03c0\u03cc \u03c3\u03b1\u03c2 \u03bc\u03bf\u03c5 \u03c3\u03bf\u03c5 \u03b5\u03af\u03bd\u03b1\u03b9 "
                         u"\u03b3\u03b9\u03b1 \u03c0\u03bf\u03c5 \u03bc\u03b9\u03b1 \u03ad\u03bd\u03b1".split())
_CYRILLIC_WORDS = frozenset(u"\u0438 \u0432 \u043d\u0435 \u0447\u0442\u043e \u044f \u043d\u0430 \u044d\u0442\u043e \u0441 \u0442\u044b \u043a\u0430\u043a \u043e\u043d \u0442\u043e "
                            u"\u0430 \u0434\u0430 \u043d\u0443 \u0432\u0441\u0435 \u043c\u044b \u0442\u0430\u043c \u0435\u0433\u043e \u0431\u044b\u043b \u0442\u044b".split())


def _word_hits(text, vocabulary):
    return sum(1 for word in text.lower().split() if word.strip(u".,!?;:\u2026-\"'") in vocabulary)


def _cyrillic_or_greek(sample):
    """``"cp1251"``, ``"cp1253"`` / ``"iso-8859-7"`` or None for bytes that are neither."""
    candidates = []
    for enc, ratio, words in (("cp1251", _cyrillic_ratio, _CYRILLIC_WORDS), ("cp1253", _greek_ratio, _GREEK_WORDS),
                              ("iso-8859-7", _greek_ratio, _GREEK_WORDS)):
        try:
            text = sample.decode(enc)
        except UnicodeDecodeError:
            continue
        if ratio(text) > 0.5:
            candidates.append((_word_hits(text, words), enc))
    if not candidates:
        return None
    return max(candidates, key=lambda c: c[0])[1]


def decode(data):
    """Return ``(text, encoding)`` for raw subtitle bytes."""
    for bom, enc in _BOMS:
        if data.startswith(bom):
            return data.decode(enc), enc
    try:
        return data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        pass
    try:  # Optional: Kodi ships script.module.chardet
        import chardet  # noqa

        guess = chardet.detect(data[:200000])
        if guess and guess.get("encoding") and (guess.get("confidence") or 0) >= 0.7:
            try:
                return data.decode(guess["encoding"]), guess["encoding"].lower()
            except (LookupError, UnicodeDecodeError):
                pass
    except ImportError:
        pass
    # Heuristics for the most common legacy code pages of subtitles.
    sample = data[:100000]
    legacy = _cyrillic_or_greek(sample)
    if legacy:
        try:
            return data.decode(legacy), legacy
        except UnicodeDecodeError:
            pass
    for enc in ("cp1252", "cp1250", "latin-1"):
        try:
            return data.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace"), "utf-8"
