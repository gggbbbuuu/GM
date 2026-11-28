# -*- coding: utf-8 -*-
"""Lightweight, offline language guess for subtitle text.

Good enough to tell the language of a whole subtitle file (thousands of
words). It is only used to rank or skip candidate files; the translation
engines detect the source language themselves.
"""
import re

_WORD_RE = re.compile(r"[^\W\d_]+", re.UNICODE)

_STOPWORDS = {
    "en": "the you and to of is it that in what this have be not for are on with your was my me we he",
    "fr": "le la les de et un une est pas je tu vous il que qui ne ce des du en on nous mais pour",
    "es": "el la los las de y que en un una es no por con para lo se te mi pero qué está",
    "it": "il la di che e non un una per sono ho mi ti è lo gli del della ma questo cosa",
    "de": "der die das und ist nicht ich du sie es ein eine zu mit den was wir auf ja aber",
    "pt": "o a os as de e que não um uma é eu você com para isso se do da está mas",
    "nl": "de het een en is niet ik je dat wat van we hij zijn op met maar dit",
    "pl": "nie to się jest że na co jak tak ja mi ty go do za ale czy już",
    "tr": "bir ve bu ne de da ben sen için mi değil çok var o ama gibi",
    "sv": "och det är att jag inte en på du som med har vad för den",
    "da": "og det er at jeg ikke en på du som med har hvad til den",
    "ro": "și nu este în că de pe la o un ce eu tu cu mai",
    "cs": "a je to že se na ne v co jsem jak ale tak by",
    "hu": "a az és nem egy hogy van is ez mi meg de csak",
    "id": "dan yang tidak ini itu aku kau di ke apa saya kamu ada",
    "fi": "ja on ei se että mitä minä sinä hän olen mutta niin",
}
_STOPSETS = {lang: set(words.split()) for lang, words in _STOPWORDS.items()}

# (code, predicate on a character)
_SCRIPTS = (
    ("ko", lambda c: "가" <= c <= "힯"),
    ("ja", lambda c: "぀" <= c <= "ヿ"),
    ("zh-CN", lambda c: "一" <= c <= "鿿"),
    ("th", lambda c: "฀" <= c <= "๿"),
    ("hi", lambda c: "ऀ" <= c <= "ॿ"),
    ("he", lambda c: "֐" <= c <= "׿"),
    ("el", lambda c: "Ͱ" <= c <= "Ͽ"),
    ("ar", lambda c: "؀" <= c <= "ۿ"),
    ("ru", lambda c: "Ѐ" <= c <= "ӿ"),
)


def detect(text):
    """Return a language code or None when unsure."""
    letters = [c for c in text if c.isalpha()]
    if len(letters) < 20:
        return None
    counts = {}
    for code, predicate in _SCRIPTS:
        counts[code] = sum(1 for c in letters if predicate(c))
    # Japanese uses kanji too: any kana means Japanese.
    if counts["ja"] > len(letters) * 0.05:
        return "ja"
    code, best = max(counts.items(), key=lambda kv: kv[1])
    if best > len(letters) * 0.3:
        if code == "ru" and any(c in "іїєґІЇЄҐ" for c in text):
            return "uk"
        if code == "ar" and any(c in "پچژگ" for c in text):
            return "fa"
        return code
    words = [w.lower() for w in _WORD_RE.findall(text)]
    if len(words) < 10:
        return None
    scores = {}
    for lang, stopset in _STOPSETS.items():
        scores[lang] = sum(1 for w in words if w in stopset)
    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    (lang, top), (_, second) = ranked[0], ranked[1]
    if top < max(3, len(words) * 0.05) or top < second * 1.2:
        return None
    if lang == "pt":
        return "pt-BR" if any(w in ("você", "vocês", "tá") for w in words) else "pt-PT"
    return lang
