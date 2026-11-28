# -*- coding: utf-8 -*-
"""Supported target languages and code conversions.

The 50 languages below are the ones proposed first in the settings. Each entry
holds the codes that the different engines and Kodi expect.
"""
from collections import namedtuple

Language = namedtuple(
    "Language",
    "code name_en name_fr kodi_name iso639_2 google deepl",
)

# code: canonical code used by SubTranslate and in output file names.
# kodi_name: English name understood by Kodi's language code expander.
# google / deepl: code expected by each engine (None = not supported statically).
LANGUAGES = [
    Language("en", "English", "Anglais", "English", "eng", "en", "EN-US"),
    Language("fr", "French", "Français", "French", "fre", "fr", "FR"),
    Language("es", "Spanish", "Espagnol", "Spanish", "spa", "es", "ES"),
    Language("pt-BR", "Portuguese (Brazil)", "Portugais (Brésil)", "Portuguese (Brazil)", "pob", "pt", "PT-BR"),
    Language("pt-PT", "Portuguese (Portugal)", "Portugais (Portugal)", "Portuguese", "por", "pt-PT", "PT-PT"),
    Language("de", "German", "Allemand", "German", "ger", "de", "DE"),
    Language("it", "Italian", "Italien", "Italian", "ita", "it", "IT"),
    Language("nl", "Dutch", "Néerlandais", "Dutch", "dut", "nl", "NL"),
    Language("ru", "Russian", "Russe", "Russian", "rus", "ru", "RU"),
    Language("pl", "Polish", "Polonais", "Polish", "pol", "pl", "PL"),
    Language("tr", "Turkish", "Turc", "Turkish", "tur", "tr", "TR"),
    Language("ar", "Arabic", "Arabe", "Arabic", "ara", "ar", "AR"),
    Language("zh-CN", "Chinese (Simplified)", "Chinois simplifié", "Chinese", "chi", "zh-CN", "ZH-HANS"),
    Language("zh-TW", "Chinese (Traditional)", "Chinois traditionnel", "Chinese", "zht", "zh-TW", "ZH-HANT"),
    Language("ja", "Japanese", "Japonais", "Japanese", "jpn", "ja", "JA"),
    Language("ko", "Korean", "Coréen", "Korean", "kor", "ko", "KO"),
    Language("hi", "Hindi", "Hindi", "Hindi", "hin", "hi", None),
    Language("id", "Indonesian", "Indonésien", "Indonesian", "ind", "id", "ID"),
    Language("vi", "Vietnamese", "Vietnamien", "Vietnamese", "vie", "vi", "VI"),
    Language("th", "Thai", "Thaï", "Thai", "tha", "th", "TH"),
    Language("uk", "Ukrainian", "Ukrainien", "Ukrainian", "ukr", "uk", "UK"),
    Language("ro", "Romanian", "Roumain", "Romanian", "rum", "ro", "RO"),
    Language("el", "Greek", "Grec", "Greek", "gre", "el", "EL"),
    Language("cs", "Czech", "Tchèque", "Czech", "cze", "cs", "CS"),
    Language("hu", "Hungarian", "Hongrois", "Hungarian", "hun", "hu", "HU"),
    Language("sv", "Swedish", "Suédois", "Swedish", "swe", "sv", "SV"),
    Language("da", "Danish", "Danois", "Danish", "dan", "da", "DA"),
    Language("nb", "Norwegian (Bokmal)", "Norvégien (bokmål)", "Norwegian", "nor", "no", "NB"),
    Language("fi", "Finnish", "Finnois", "Finnish", "fin", "fi", "FI"),
    Language("he", "Hebrew", "Hébreu", "Hebrew", "heb", "iw", "HE"),
    Language("fa", "Persian", "Persan", "Persian", "per", "fa", None),
    Language("bg", "Bulgarian", "Bulgare", "Bulgarian", "bul", "bg", "BG"),
    Language("hr", "Croatian", "Croate", "Croatian", "hrv", "hr", None),
    Language("sr", "Serbian", "Serbe", "Serbian", "scc", "sr", None),
    Language("sk", "Slovak", "Slovaque", "Slovak", "slo", "sk", "SK"),
    Language("sl", "Slovenian", "Slovène", "Slovenian", "slv", "sl", "SL"),
    Language("lt", "Lithuanian", "Lituanien", "Lithuanian", "lit", "lt", "LT"),
    Language("lv", "Latvian", "Letton", "Latvian", "lav", "lv", "LV"),
    Language("et", "Estonian", "Estonien", "Estonian", "est", "et", "ET"),
    Language("ms", "Malay", "Malais", "Malay", "may", "ms", None),
    Language("tl", "Filipino", "Filipino (tagalog)", "Tagalog", "tgl", "tl", None),
    Language("bn", "Bengali", "Bengali", "Bengali", "ben", "bn", None),
    Language("ur", "Urdu", "Ourdou", "Urdu", "urd", "ur", None),
    Language("ta", "Tamil", "Tamoul", "Tamil", "tam", "ta", None),
    Language("te", "Telugu", "Télougou", "Telugu", "tel", "te", None),
    Language("ca", "Catalan", "Catalan", "Catalan", "cat", "ca", None),
    Language("sw", "Swahili", "Swahili", "Swahili", "swa", "sw", None),
    Language("bs", "Bosnian", "Bosnien", "Bosnian", "bos", "bs", None),
    Language("sq", "Albanian", "Albanais", "Albanian", "alb", "sq", None),
    Language("mk", "Macedonian", "Macédonien", "Macedonian", "mac", "mk", None),
]

_BY_CODE = {lang.code.lower(): lang for lang in LANGUAGES}

# Extra aliases used in subtitle file names and by Kodi / subtitle sites.
_ALIASES = {
    "pt": "pt-PT", "pb": "pt-BR", "pt-br": "pt-BR", "ptbr": "pt-BR", "pob": "pt-BR",
    "brazilian": "pt-BR", "portuguese-br": "pt-BR",
    "zh": "zh-CN", "chs": "zh-CN", "zh-hans": "zh-CN", "zho": "zh-CN", "chi": "zh-CN",
    "cht": "zh-TW", "zht": "zh-TW", "zh-hant": "zh-TW",
    "no": "nb", "nob": "nb", "nno": "nb", "norwegian": "nb",
    "iw": "he", "fil": "tl", "tagalog": "tl",
    "fra": "fr", "fre": "fr", "francais": "fr", "français": "fr",
    "deu": "de", "ger": "de", "deutsch": "de",
    "nld": "nl", "dut": "nl",
    "ron": "ro", "rum": "ro",
    "ell": "el", "gre": "el",
    "ces": "cs", "cze": "cs",
    "slk": "sk", "slo": "sk",
    "fas": "fa", "per": "fa", "farsi": "fa",
    "srp": "sr", "scc": "sr",
    "msa": "ms", "may": "ms",
    "sqi": "sq", "alb": "sq",
    "mkd": "mk", "mac": "mk",
    "hrv": "hr", "scr": "hr",
    "espanol": "es", "español": "es", "castellano": "es", "es-419": "es", "es-es": "es",
    "italiano": "it", "en-us": "en", "en-gb": "en",
}

_LOOKUP = {}


def _build_lookup():
    for lang in LANGUAGES:
        for key in (lang.code, lang.iso639_2, lang.name_en, lang.name_fr, lang.kodi_name):
            _LOOKUP.setdefault(key.lower(), lang.code)
    for alias, code in _ALIASES.items():
        _LOOKUP.setdefault(alias, code)


_build_lookup()


def normalize(value):
    """Return the canonical SubTranslate code for a code or a language name.

    Accepts ISO 639-1/639-2 codes, English/French names and common aliases.
    Returns None when the language is unknown.
    """
    if not value:
        return None
    key = value.strip().lower().replace("_", "-")
    if key in _LOOKUP:
        return _LOOKUP[key]
    # "en-AU" -> "en"
    base = key.split("-")[0]
    if base != key and base in _LOOKUP:
        return _LOOKUP[base]
    return None


def get(code):
    """Return the Language entry for a canonical code (or alias), or None."""
    canonical = normalize(code)
    return _BY_CODE.get(canonical.lower()) if canonical else None


def codes():
    return [lang.code for lang in LANGUAGES]


def display_name(code, french=True):
    lang = get(code)
    if lang is None:
        return code
    return lang.name_fr if french else lang.name_en


# 0.40.2~beta3: the writing system of a language (sync by ear shows a line the user can read); Latin otherwise.
_SCRIPTS = {
    "ru": "cyrillic", "uk": "cyrillic", "bg": "cyrillic", "sr": "cyrillic", "mk": "cyrillic", "be": "cyrillic",
    "kk": "cyrillic", "el": "greek", "ar": "arabic", "fa": "arabic", "ur": "arabic", "he": "hebrew",
    "zh": "han", "ja": "japanese", "ko": "hangul", "th": "thai", "hi": "devanagari", "mr": "devanagari",
    "ne": "devanagari", "bn": "bengali", "ta": "tamil", "te": "telugu", "kn": "kannada", "ml": "malayalam",
    "hy": "armenian", "ka": "georgian", "km": "khmer", "lo": "lao", "my": "myanmar", "si": "sinhala",
}


def script(code):
    """The writing system of a language code ("latin" for the others)."""
    base = (normalize(code) or code or "").split("-")[0].lower()
    return _SCRIPTS.get(base, "latin")


def same_script(a, b):
    return script(a) == script(b)


def same_language(a, b):
    """True when two codes designate the same language (ignoring regional variants)."""
    na, nb = normalize(a), normalize(b)
    if not na or not nb:
        return False
    return na.split("-")[0].lower() == nb.split("-")[0].lower()
