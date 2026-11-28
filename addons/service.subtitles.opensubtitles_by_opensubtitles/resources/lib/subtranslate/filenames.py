# -*- coding: utf-8 -*-
"""Helpers about subtitle file names."""
import os
import re

from . import languages

SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".vtt")
BILINGUAL_SUFFIX = ".bilingual.ass"  # bilingual files written by SubTranslate

# Tokens found in subtitle names that are not languages.
_FLAGS = {"forced", "sdh", "hi", "cc", "default", "full", "subs", "sub", "subtitles", "eng-sdh"}


def language_from_filename(path):
    """Guess the language from a name like ``Movie.2024.en.forced.srt``.

    Only the last tokens are examined so that words of the title are not
    mistaken for languages. Returns a canonical code or None.
    """
    name = os.path.basename(path)
    stem, _ = os.path.splitext(name)
    tokens = re.split(r"[._\s\[\]()]+", stem)
    tokens = [t for t in tokens if t]
    checked = 0
    for token in reversed(tokens):
        low = token.lower()
        if low in _FLAGS:
            continue
        checked += 1
        # Short tokens only (codes) or full language names.
        if len(low) <= 3 or "-" in low or low.isalpha():
            code = languages.normalize(low)
            if code:
                return code
        if checked >= 2:
            break
    return None


def is_subtitle(path):
    """A subtitle SubTranslate can read (not one of its own bilingual files)."""
    low = path.lower()
    return low.endswith(SUBTITLE_EXTENSIONS) and not low.endswith(BILINGUAL_SUFFIX)


def output_name(source_path, target, video_path=None, extension=".srt"):
    """``Movie.en.srt`` -> ``Movie.fr.srt`` (or based on the video name)."""
    if video_path:
        base = os.path.splitext(os.path.basename(video_path))[0]
    else:
        stem = os.path.splitext(os.path.basename(source_path))[0]
        lang = language_from_filename(source_path)
        base = stem
        if lang:
            parts = stem.split(".")
            # Remove the language and flag tokens at the end.
            while len(parts) > 1 and (
                parts[-1].lower() in _FLAGS or languages.normalize(parts[-1]) == lang
            ):
                parts.pop()
            base = ".".join(parts)
    return "%s.%s%s" % (base, target, extension)


# -- names shown by Kodi ----------------------------------------------------------------------
# Kodi names an external subtitle after its file: the words of the name (cut at spaces, dots and
# hyphens) except the language, read from the END (the first word that looks like a language or a
# country code is taken as the language). So the language code is always the last word, and it is a
# code Kodi maps to the right language ("pt-BR" would give "BR" = Breton).
_KODI_CODES = {"pt-BR": "pb", "pt-PT": "pt", "zh-CN": "zh", "zh-TW": "zh"}
_QUALITY = ("2160p", "1080p", "720p", "576p", "480p", "4k", "uhd", "remux", "bluray", "blu-ray", "bdrip",
            "brrip", "web-dl", "webdl", "webrip", "web", "hdtv", "hdrip", "dvdrip", "dvd", "hdr", "dv", "x265",
            "hevc", "x264", "h264", "h265", "10bit")
_UNSAFE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_YEAR_OR_EPISODE = re.compile(r"^(?:(?:19|20)\d\d|s\d{1,2}e\d{1,3}|\d{1,2}x\d{2,3})$", re.I)
MAX_TITLE = 30


def kodi_language_token(code):
    lang = languages.get(code)
    if lang is None:
        return (code or "und").split("-")[0].lower()
    return _KODI_CODES.get(lang.code, lang.code.split("-")[0].lower())


def release_group(name):
    """``EVO`` in ``Dune.2021.1080p.HDRip.X264-EVO``, ``YTS.MX`` in ``...x264-[YTS.MX]`` ("" if none)."""
    stem = os.path.splitext(os.path.basename(name or ""))[0] if re.search(r"\.\w{2,4}$", name or "") else (name or "")
    stem = re.sub(r"(\.[a-z]{2,3}(-[a-z]{2})?)+$", "", stem, flags=re.I)  # language suffixes (.en, .pt-br)
    match = re.search(r"-\s*\[?([A-Za-z0-9][A-Za-z0-9.]{1,24}?)\]?$", stem)
    if not match:
        return ""
    group = match.group(1).strip(".")
    if group.lower() in _QUALITY or group.lower() in ("dl", "rip") or group.isdigit():
        return ""
    return group


def short_release(name):
    """``Dune 2021 1080p WEBRip EVO``: title and year (or episode), quality and group, kept short."""
    if not name:
        return ""
    group = release_group(name)
    base = os.path.basename(name)
    stem = re.sub(r"\.(srt|ass|ssa|vtt|sub|zip)$", "", base, flags=re.I)
    if group:
        stem = stem[:stem.rfind(group)].rstrip("-[ .")
    tokens = [t for t in re.split(r"[.\s_\[\]()]+", stem) if t]
    while len(tokens) > 1 and (tokens[-1].lower() in _FLAGS or (
            len(tokens[-1]) <= 3 and languages.normalize(tokens[-1]))):
        tokens.pop()  # language and flags at the end (Movie.en, Movie.fr.forced)
    title, quality, rest = [], [], False
    for token in tokens:
        low = token.lower()
        if low in _QUALITY or re.match(r"^\d{3,4}p$", low):
            rest = True
            if len(quality) < 2 and low not in ("x264", "x265", "h264", "h265", "hevc", "10bit"):
                quality.append(token)
            continue
        if rest:
            continue
        title.append(token)
        if _YEAR_OR_EPISODE.match(token):
            rest = True
    marker = title.pop() if title and _YEAR_OR_EPISODE.match(title[-1]) else ""
    text = " ".join(title)
    if len(text) > MAX_TITLE:
        text = text[:MAX_TITLE].rsplit(" ", 1)[0]
    if marker:
        text = ("%s %s" % (text, marker)).strip()
    parts = [text] + quality + ([group] if group else [])
    return _UNSAFE.sub("", " ".join(p for p in parts if p)).strip()


CARDS_TAG = "Ctx"  # in the names of the versions carrying Context Cards (0.37.0)
MARK = "OS\u00b7"  # "OS·": every subtitle made by this add-on starts with it (no hyphen: Kodi would show a space)


class OutputNames(object):
    """Files of one translation, named for Kodi's subtitle list.

    ``OS·EN»FR Dune 2021 1080p WEBRip EVO.fr.srt`` (translation),
    ``OS·Dual EN»FR ... .fr.ass`` (bilingual from a translation),
    ``OS·Dual EN+FR ... .fr.ass`` (bilingual made of two existing subtitles).
    """

    def __init__(self, folder, target, source_lang=None, source_name="", merged=False, cards=False):
        self.folder = folder if folder.endswith("/") else folder + "/"
        self.target = target
        self.source_lang = source_lang
        self.source_name = source_name or ""
        self.merged = bool(merged)
        self.cards = bool(cards)  # with Context Cards (0.37.0): both versions are ASS files, named "... Ctx"

    @staticmethod
    def _code(code):
        lang = languages.get(code) if code else None
        return (lang.code if lang else (code or "?")).split("-")[0].upper()

    def _name(self, prefix, extension):
        short = short_release(self.source_name)
        if self.cards:
            prefix, extension = prefix + " " + CARDS_TAG, ".ass"
        words = " ".join(p for p in (MARK + prefix, short) if p)
        return "%s%s.%s%s" % (self.folder, words, kodi_language_token(self.target), extension)

    @property
    def simple(self):
        if self.merged:  # the subtitle in the target language, as it is
            return self._name(self._code(self.target), ".srt")
        return self._name("%s»%s" % (self._code(self.source_lang), self._code(self.target)), ".srt")

    @property
    def bilingual(self):
        sign = "+" if self.merged else "»"
        return self._name("Dual %s%s%s" % (self._code(self.source_lang), sign, self._code(self.target)), ".ass")

    @property
    def original(self):
        return self.folder + "original.srt"

    @property
    def translation(self):
        """The plain translation (SRT), kept next to the versions given to Kodi."""
        return self.folder + "translation.srt"

    def path(self, bilingual):
        return self.bilingual if bilingual else self.simple

    def in_folder(self, folder):
        return OutputNames(folder, self.target, self.source_lang, self.source_name, self.merged, self.cards)

    def to_dict(self):
        return {"folder": self.folder, "target": self.target, "source_lang": self.source_lang,
                "source_name": self.source_name, "merged": self.merged, "cards": self.cards}

    @classmethod
    def from_dict(cls, data):
        return cls(data["folder"], data["target"], data.get("source_lang"), data.get("source_name", ""),
                   data.get("merged", False), data.get("cards", False))
