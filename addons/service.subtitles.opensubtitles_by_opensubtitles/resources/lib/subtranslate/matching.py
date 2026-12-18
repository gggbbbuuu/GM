# -*- coding: utf-8 -*-
"""Does a subtitle belong to the video being played?

Streaming add-ons (POV, Umbrella, Fen Light...) play URLs, so subtitles can
not be matched by folder. The video is described by Kodi's info labels
(show, season, episode, title, year) and by the file name found in the URL;
subtitle names are compared with that description.
"""
import os
import re

try:
    from urllib.parse import unquote, urlparse
except ImportError:  # pragma: no cover
    raise

_EPISODE_RES = (
    re.compile(r"(?<![a-z0-9])s(\d{1,2})[ ._-]?e(\d{1,3})(?!\d)", re.I),
    re.compile(r"(?<![a-z0-9])(\d{1,2})x(\d{2,3})(?![0-9])", re.I),
    re.compile(r"season[ ._-]?(\d{1,2})[ ._-]*episode[ ._-]?(\d{1,3})", re.I),
)
_YEAR_RE = re.compile(r"(?<!\d)(19[3-9]\d|20[0-4]\d)(?!\d)")
_WORD_RE = re.compile(r"[a-z0-9]+")
_STOP = {"the", "a", "an", "of", "and", "le", "la", "les", "de", "des", "du", "et"}
_RELEASE_NOISE = {"srt", "sub", "subs", "en", "eng", "english", "fr", "fre", "french", "forced", "sdh", "hi",
                  "mkv", "mp4", "avi"}


def parse_episode(name):
    """``(season, episode)`` found in a name, or None."""
    for regex in _EPISODE_RES:
        match = regex.search(name or "")
        if match:
            return int(match.group(1)), int(match.group(2))
    return None


def strip_episode(name):
    """The name of a show without what follows its episode marker: ``Show S01E02`` or ``Show.S01E02.Title`` ->
    ``Show``. The name unchanged when it has no marker, or nothing before it."""
    starts = [m.start() for m in (regex.search(name or "") for regex in _EPISODE_RES) if m]
    cleaned = (name or "")[:min(starts)].strip(" ._-([") if starts else ""
    return cleaned or (name or "")


_COUNTRY = {"us", "uk", "gb", "au", "ca", "nz"}  # "Paradise (US)": the same show
_BRACKETS_RE = re.compile(r"\[[^\]]*\]")


def show_part(name):
    """Words of a subtitle name before its episode number ("paradise pd" in ``Paradise.PD.S01E02.srt``), without
    a year, a country or a [tag]; [] when the name gives no show."""
    stem = _BRACKETS_RE.sub(" ", os.path.splitext(os.path.basename(name or ""))[0])
    starts = [m.start() for m in (regex.search(stem) for regex in _EPISODE_RES) if m]
    if not starts:
        return []
    return [w for w in words(stem[:min(starts)]) if w not in _COUNTRY and not _YEAR_RE.fullmatch(w)]


def other_show(subtitle_name, show):
    """True when the name is clearly of another show: it holds every word of ``show`` and more ("Paradise PD" or
    "Bird in Paradise" for "Paradise": 2026-12-06, user report)."""
    part = show_part(subtitle_name)
    mine = [w for w in words(show) if w not in _COUNTRY and not _YEAR_RE.fullmatch(w)]
    if not part or not mine or "".join(part) == "".join(mine):
        return False
    return set(mine) < set(part)


def parse_year(name):
    match = _YEAR_RE.search(name or "")
    return int(match.group(1)) if match else None


def words(text):
    return [w for w in _WORD_RE.findall((text or "").lower()) if w not in _STOP]


# Source of a release, by family: two releases of the same family usually share their timing.
_SOURCES = (
    ("bluray", r"blu-?ray|bdrip|brrip|bdremux|remux|bd25|bd50"),
    ("web", r"web-?dl|web-?rip|webrip|web|amzn|dsnp|hmax|atvp"),
    ("hdtv", r"hdtv|pdtv"),
    ("dvd", r"dvdrip|dvd-?rip|dvd"),
)
_RESOLUTION_RE = re.compile(r"(?<![a-z0-9])(2160|1080|720|576|480)p(?![a-z0-9])")


def release_signature(name):
    """``(group, source, resolution)`` of a release name, lower case ("" when unknown).

    Only the version part counts: the title, year and episode are the same for every candidate.
    """
    from .filenames import release_group

    low = os.path.basename(name or "").lower()
    source = ""
    for family, pattern in _SOURCES:
        if re.search(r"(?<![a-z0-9])(?:%s)(?![a-z0-9])" % pattern, low):
            source = family
            break
    resolution = _RESOLUTION_RE.search(low)
    return release_group(name).lower(), source, resolution.group(1) if resolution else ""


def same_release(a, b):
    """True when two release names designate the same version, hence most likely the same timing.

    - both groups known: same group, and no conflicting source;
    - otherwise: same source and no conflicting resolution (a bare title says nothing).
    """
    group_a, source_a, res_a = release_signature(a)
    group_b, source_b, res_b = release_signature(b)
    if group_a and group_b:
        return group_a == group_b and not (source_a and source_b and source_a != source_b)
    if not (source_a and source_b) or source_a != source_b:
        return False
    return not (res_a and res_b and res_a != res_b)


# 2026-12-16 (user request: other versions accepted more widely, never a subtitle that does not match): the marks of
# a subtitle that is not the whole dialogue, and of a cut of the video (its timing differs from the other cuts)
_FORCED_RE = re.compile(r"forced|foreign[ ._-]?parts", re.I)
_CUTS = (("extended", r"extended"), ("directors", r"director'?s[ ._-]?cut|\bdc\b"), ("unrated", r"unrated|uncut"),
         ("theatrical", r"theatrical"), ("imax", r"imax"))


def _title_free(name, media):
    """The name without the words of the title (a film called "Forced Entry" is not a forced subtitle)."""
    low = os.path.basename(name or "").lower()
    title = getattr(media, "name_words", None) or set() if media is not None else set()
    for word in title:
        low = re.sub(r"(?<![a-z0-9])%s(?![a-z0-9])" % re.escape(word), " ", low)
    return low


def forced_name(name, media=None):
    """True when the name says a forced subtitle (only the lines in a foreign language: a few lines)."""
    return bool(_FORCED_RE.search(_title_free(name, media)))


def cut_marks(name, media=None):
    """The cuts the name speaks of ("extended", "directors"...), as a frozenset."""
    low = _title_free(name, media)
    return frozenset(cut for cut, pattern in _CUTS if re.search(r"(?<![a-z0-9])(?:%s)(?![a-z0-9])" % pattern, low))


def same_video(subtitle_name, media):
    """2026-12-16: the name of a subtitle says the very video played, whatever its version: the episode read in it
    (an episode), or all the words of the title and no other year (a movie); not a forced subtitle, not another
    cut. ("1080p.BluRay.x265-YAWNiX" says nothing: refused.)"""
    if media is None or not subtitle_name or forced_name(subtitle_name, media):
        return False
    video_name = getattr(media, "filename", "") or ""
    if cut_marks(subtitle_name, media) != cut_marks(video_name, media):
        return False
    score = match_score(subtitle_name, media)
    if score is None:
        return False
    name = os.path.basename(subtitle_name)
    if media.is_episode:
        return parse_episode(name) == (media.season, media.episode)
    title = media.name_words
    if not title or not title <= set(words(os.path.splitext(name)[0])):
        return False
    year = parse_year(name)
    return not (year and media.year and year != media.year)


# 0.39.2~beta4 (user request): the language of the audio, from the tags of a release name. beta5: read only in
# the technical part of the name (from the year, SxxEyy, resolution or source: never a word of the title), and
# only used when the file has one audio track. "VOSTFR" (original with French subtitles) says nothing.
_DUB_TAGS = {
    "french": "fr", "truefrench": "fr", "vff": "fr", "vfq": "fr", "vfi": "fr", "vf": "fr", "vf2": "fr",
    "german": "de", "deutsch": "de", "ita": "it", "italian": "it", "castellano": "es", "latino": "es",
    "spanish": "es", "esp": "es", "spa": "es", "dublado": "pt-BR", "brazilian": "pt-BR", "por": "pt",
    "portuguese": "pt", "pldub": "pl", "dubpl": "pl", "polish": "pl", "pol": "pl", "pl": "pl",
    "rus": "ru", "russian": "ru", "ukr": "uk", "ukrainian": "uk", "cz": "cs", "czech": "cs", "hun": "hu",
    "hungarian": "hu", "tur": "tr", "turkish": "tr", "gre": "el", "greek": "el", "rom": "ro", "rum": "ro",
    "romanian": "ro", "bul": "bg", "bulgarian": "bg", "swe": "sv", "swedish": "sv", "nor": "no",
    "norwegian": "no", "dan": "da", "danish": "da", "fin": "fi", "finnish": "fi", "dut": "nl", "dutch": "nl",
    "nl": "nl", "flemish": "nl", "jap": "ja", "jpn": "ja", "japanese": "ja", "kor": "ko", "korean": "ko",
    "chi": "zh", "chinese": "zh", "mandarin": "zh", "cantonese": "zh", "hin": "hi", "hindi": "hi",
    "tamil": "ta", "telugu": "te", "ara": "ar", "arabic": "ar", "heb": "he", "hebrew": "he", "thai": "th",
    "vie": "vi", "vietnamese": "vi", "ind": "id", "indonesian": "id", "eng": "en", "english": "en",
}
_SEVERAL_TAGS = ("multi", "dual", "dl")  # several audio tracks: the one played is not said
_RELEASE_START = re.compile(
    r"(?:^|[ ._\-\[(])(?:(?:19|20)\d\d|s\d{1,2}e\d{1,3}|\d{3,4}p|web(?:-?dl|rip)?|bluray|bdrip|brrip|dvdrip"
    r"|hdtv|remux)(?=$|[ ._\-\])])", re.I)
DUBBED = "dubbed"  # the name speaks of a dub, or of several languages: the one played is not known


def dubbed_language(name):
    """Language of the audio said by a release name ("Movie.2010.TRUEFRENCH.1080p" -> "fr"); ``DUBBED`` when it
    says "DUBBED" alone, several languages or several tracks (MULTI, DUAL, DL); None when it says nothing."""
    stem = os.path.splitext(name or "")[0]
    start = _RELEASE_START.search(stem)
    if not start:
        return None
    words = re.split(r"[^A-Za-z0-9]+", stem[start.start():].lower())
    found = []
    for word in words:
        if word in _DUB_TAGS and _DUB_TAGS[word] not in found:
            found.append(_DUB_TAGS[word])
    several = any(word in _SEVERAL_TAGS for word in words)
    if len(found) == 1 and not several:
        return found[0]  # "GERMAN.DUBBED" too
    if found or several or "dubbed" in words:
        return DUBBED
    return None


def filename_from_url(url):
    """``https://host/d/x/Show.S01E02.1080p.mkv?token=1`` -> ``Show.S01E02.1080p.mkv``."""
    if not url:
        return ""
    path = url.split("|")[0]  # Kodi URL options (headers)
    if "://" in path:
        path = urlparse(path).path
    return unquote(os.path.basename(path.rstrip("/")))


VIDEO_EXTENSIONS = (".mkv", ".mp4", ".avi", ".m4v", ".ts", ".m2ts", ".mov", ".webm", ".wmv", ".mpg", ".mpeg", ".flv")
_GENERIC_NAMES = {"video", "stream", "file", "index", "playlist", "master", "dl", "download", "play", "movie",
                  "media", "content", "manifest", "watch", "get"}
_QUALITY_RE = re.compile(r"(?:^|[ ._-])(?:\d{3,4}p|2160p|4k|uhd|web-?dl|webrip|bluray|bdrip|brrip|hdtv|remux|x26[45]|"
                         r"h\.?26[45]|hevc|dvdrip|hdr|amzn|dsnp|nf|atvp|hmax)(?:$|[ ._-])", re.I)


def release_like(name):
    """2026-12-14 (user request: the name of a debrid file): ``name`` looks like the name of a video release
    (a video file name with an episode, a year or quality marks), not a generic word ("dl", "video.mp4")."""
    if not name:
        return False
    stem, ext = os.path.splitext(name)
    if ext.lower() not in VIDEO_EXTENSIONS and not (parse_episode(name) or _QUALITY_RE.search(name)):
        return False
    if stem.lower() in _GENERIC_NAMES or len(stem) < 6:
        return False
    return bool(parse_episode(name) or parse_year(name) or _QUALITY_RE.search(stem))


def name_from_release(name):
    """``Only.Murders.in.the.Building.S03E01.2160p...mkv`` -> ``Only Murders in the Building``: the words before the
    episode, the year or the quality marks, or "" when nothing is left."""
    stem = _BRACKETS_RE.sub(" ", os.path.splitext(os.path.basename(name or ""))[0])
    # 2026-12-16 (Graylog): the episode number put before the name ("05.Secret City.s01.E05...") is not part of it
    found = parse_episode(stem)
    lead = re.match(r"(0\d{1,2})[._ ]+(?=[^\W\d_])", stem)  # zero-padded only: "30.Rock.S01E30" keeps "30"
    if found and lead and int(lead.group(1)) == found[1]:
        stem = stem[lead.end():]
    cut = _name_part(stem)
    if not cut and found:
        # 2026-12-16 (Graylog, plugin.niv.lostfilm: "S01E01 | Monsalvat (2023)"): the episode first, then the name
        # after a separator ("|", "/", " - "); without one, the words after may be the episode's own title
        after = re.split(_EPISODE_SPLIT, stem, maxsplit=1, flags=re.I)
        tail = re.match(r"\s*(?:\||/|-\s)\s*(.+)", after[2]) if len(after) == 3 else None
        if tail:
            cut = _name_part(tail.group(1))
    return cut


_EPISODE_SPLIT = r"(s\d{1,2}[ ._-]?e\d{1,3}(?!\d)|(?<![a-z0-9])\d{1,2}x\d{2,3}(?!\d))"


def _name_part(text):
    """The words of ``text`` before an episode, a year or quality marks ("" when fewer than 2 characters)."""
    cut = re.split(r"(?:^|[ ._-])(?:s\d{1,2}[ ._-]?e\d|\d{1,2}x\d{2}|19\d\d|20\d\d|\d{3,4}p|2160p|4k)|\s[(|/]",
                   text, maxsplit=1, flags=re.I)[0]
    cut = re.sub(r"[._]+", " ", cut).strip(" -|/(")
    return cut if len(cut) >= 2 else ""


def _int(value):
    try:
        number = int(value)
        return number if number >= 0 else None
    except (TypeError, ValueError):
        return None


_KODI_TAGS = re.compile(r"\[/?(?:B|I|LIGHT|CR|UPPERCASE|LOWERCASE|CAPITALIZE|COLOR[^\]]*)\]", re.I)


def kodi_label_text(text):
    """2026-12-16: a label of Kodi without its formatting tags ("[COLOR=FF0166FC]1080p[/COLOR]" -> "1080p")."""
    return re.sub(r"\s+", " ", _KODI_TAGS.sub("", text or "")).strip()


# 2026-12-16 (Graylog, IPTV add-ons: "GR - Nothing to Lose - 2026", "EN - Baby S03E01", "[FR] ..."): the language or
# country of a channel's list before the name; upper case and known codes only ("UP - ..." stays)
_LANG_TAGS = {"EN", "ENG", "GR", "GRE", "EL", "FR", "FRA", "VF", "VOSTFR", "DE", "GER", "ES", "SPA", "IT", "ITA", "NL",
              "PL", "PT", "BR", "RU", "TR", "AR", "ARA", "AL", "RO", "HU", "CZ", "SK", "HR", "RS", "SR", "BG", "SE",
              "SW", "NO", "DK", "FI", "UK", "US", "USA", "IN", "HI", "MX", "LAT", "LATAM", "EX", "KR", "JP", "CN",
              "IR", "IL", "UA", "MULTI", "VO", "VOST", "SUB"}
_LANG_TAG_RE = re.compile(r"^\s*(?:\[([A-Z]{2,6})\]\s*[-|:]?|\(([A-Z]{2,6})\)\s*[-|:]?|([A-Z]{2,6})\s*[-|:])\s+(?=\S)")
_TITLE_YEAR_RE = re.compile(r"\s+(?:-\s+|\()((?:19|20)\d\d)\)?\s*$")


def channel_title(text):
    """``(name, year)`` of a title given by an IPTV list: without the language tag before it ("GR - "), and its year
    after it ("Nothing to Lose - 2026", "Dog (2026)": year None when there is none)."""
    match = _LANG_TAG_RE.match(text or "")
    if match and (match.group(1) or match.group(2) or match.group(3)) in _LANG_TAGS:
        text = text[match.end():]
    year = None
    found = _TITLE_YEAR_RE.search(text or "")
    if found and re.search(r"[^\W\d_]{2,}", text[:found.start()]):  # a name before ("1x01 (2026)" stays)
        text, year = text[:found.start()].strip(), int(found.group(1))
    return text, year


class MediaRef(object):
    """What is being played."""

    def __init__(self, title="", show="", season=None, episode=None, year=None, filename="",
                 imdb="", tmdb="", tvdb=""):
        self.title, title_year = channel_title(kodi_label_text(title))
        self.show = channel_title(kodi_label_text(show))[0]
        self.season = _int(season)
        self.episode = _int(episode)
        self.year = _int(year) or title_year
        self.filename = filename or ""
        self.imdb = imdb if imdb and str(imdb).startswith("tt") else ""
        self.tmdb = str(tmdb or "")
        self.tvdb = str(tvdb or "")
        self.filehash = ""  # video fingerprint (BSPlayer), computed on demand
        self.filesize = 0
        # 2026-12-16 (Graylog: "Murderbot" never found; TorrServe gives the file name as the title,
        # "Murderbot.S01E02.[COLOR=FF0166FC]1080p[/COLOR].rus.LostFilm.TV.mkv"): a title that is the name of a release
        # is read as one (the show, the episode), not searched as it is
        # ours: only a title written like a file (a video extension or quality marks): "Blade Runner 2099 S01E01",
        # a title with its episode, stays a title (``strip_episode`` below)
        written_as_file = bool(_QUALITY_RE.search(self.title)) or \
            os.path.splitext(self.title)[1].lower() in VIDEO_EXTENSIONS
        if written_as_file and not self.show and release_like(self.title) and not (self.imdb or self.tmdb or self.tvdb):
            if not release_like(self.filename):
                self.filename = self.title
            self.title = ""
        found = parse_episode(self.filename)
        if found and (self.season is None or self.episode is None or self.episode == 0):
            self.season, self.episode = found
        # 2026-12-14 (user request): nothing told by Kodi but the name of a release (a debrid file...): its title, only
        # when it is sure (an episode number, or a year for a film)
        self.guessed = False
        if not (self.title or self.show or self.imdb or self.tmdb or self.tvdb) and release_like(self.filename):
            name = name_from_release(self.filename)
            if name and found:
                self.show, self.guessed = name, True
            elif name and parse_year(self.filename):
                self.title, self.guessed = name, True
        if self.year is None:
            self.year = parse_year(self.filename)
        # Some streams give the episode inside the name: no show, and a title "Show S01E02" (or a show with it).
        # The sources search for what comes before the marker ("Show S01E02 S01E02" found nothing).
        for attr in ("show", "title"):
            value = getattr(self, attr)
            name = strip_episode(value)
            if name != value:
                found = parse_episode(value)
                if found and (self.season is None or self.episode is None):
                    self.season, self.episode = found
                if attr == "title" and not self.show:
                    self.show, self.title = name, ""
                else:
                    setattr(self, attr, name)

    @classmethod
    def from_info(cls, info, url=""):
        return cls(title=info.get("title"), show=info.get("show"), season=info.get("season"),
                   episode=info.get("episode"), year=info.get("year"), filename=filename_from_url(url),
                   imdb=info.get("imdb"), tmdb=info.get("tmdb"), tvdb=info.get("tvdb"))

    @property
    def is_episode(self):
        return bool(self.show) and self.episode is not None or (
            not self.show and self.season is not None and self.episode is not None)

    @property
    def name_word_list(self):
        """Words (in order) of the show (episodes) or of the title (movies)."""
        if self.show:
            return words(self.show)
        if self.title:
            return words(self.title)
        stem = os.path.splitext(self.filename)[0]
        cut = re.split(r"[ ._-](?:s\d{1,2}e\d|19\d\d|20\d\d|\d{3,4}p)", stem, maxsplit=1, flags=re.I)[0]
        return words(cut)

    @property
    def name_words(self):
        """Words of the show (episodes) or of the title (movies)."""
        return set(self.name_word_list)

    @property
    def release_words(self):
        return set(words(os.path.splitext(self.filename)[0])) - self.name_words - _RELEASE_NOISE

    @property
    def release_group(self):
        """``GRP`` in ``Show.S01E02.1080p.WEB.h264-GRP.mkv`` (lower case), or ""."""
        stem = os.path.splitext(self.filename)[0]
        return stem.rsplit("-", 1)[1].lower() if "-" in stem else ""

    def describe(self):
        if self.is_episode:
            return "%s S%02dE%02d" % (self.show or self.title, self.season or 0, self.episode or 0)
        title = self.title or os.path.splitext(self.filename)[0]
        return "%s (%s)" % (title, self.year) if self.year else title


# Where the title of a release name ends: resolution, source, episode ("S01E02", "1x02", "S01", "Season").
_TITLE_END = re.compile(
    r"(?:^|[ ._\-\[(])(?:\d{3,4}p|web(?:-?dl|rip)?|bluray|bdrip|brrip|dvdrip|hdtv|remux|s\d{1,2}e\d{1,3}"
    r"|\d{1,2}x\d{2,3}|s\d{1,2}|season|complete)(?=$|[ ._\-\])|])", re.I)
# Words of a name that are not part of a title: editions, languages, codecs, groups.
_EDITION_WORDS = {"extended", "unrated", "remastered", "restored", "directors", "cut", "edition", "repack", "proper",
                  "internal", "limited", "imax", "uncut", "theatrical", "hdr", "uhd", "4k", "hevc", "x264", "x265",
                  "h264", "h265", "aac", "ac3", "dts", "10bit", "hdrip", "dvdscr", "cam", "yts", "mx", "yify",
                  "rarbg", "greek", "gre", "ell", "el", "gr", "multi", "dubbed", "retail", "us", "uk",
                  "hmax", "amzn", "nf", "dsnp", "atvp", "hulu", "pcok", "itunes", "netflix", "amazon", "disney"}
_YEAR_WORD = re.compile(r"^(?:19|20)\d\d$")


def title_words(name):
    """Words (in order) of the title part of a subtitle / release name: what comes before the resolution, the
    source or the episode, without editions, languages and noise."""
    stem = os.path.splitext(os.path.basename(name or ""))[0]
    cut = len(stem)
    for found in _TITLE_END.finditer(stem):
        if found.start() > 0:  # a name starting with "Season..." keeps it: it is the title
            cut = found.start()
            break
    return [w for w in words(stem[:cut]) if w not in _EDITION_WORDS and w not in _RELEASE_NOISE]


def title_similarity(name, media):
    """0..1: how much the title of the subtitle is the title of the video; None when it cannot say.

    - the same title written differently ("Ice Fall" / "Icefall", "Spider-Man" / "Spiderman"): 1, or a little
      less for a small difference of spelling;
    - otherwise the Dice coefficient of the words, so "Planet Dune" is not "Dune" and "Death of a Unicorn" is
      not "Time of Death".

    A year is a word of the title only when both have it ("Blade Runner 2049")."""
    wanted = [w for w in media.name_word_list if w not in _EDITION_WORDS and w not in _RELEASE_NOISE]
    found = title_words(name)
    if not wanted or not found:
        return None
    wanted_years = {w for w in wanted if _YEAR_WORD.match(w)}
    found_years = {w for w in found if _YEAR_WORD.match(w)}
    wanted = [w for w in wanted if w not in wanted_years - found_years]
    found = [w for w in found if w not in found_years - wanted_years]
    if not wanted or not found:
        return None
    common = len(set(wanted) & set(found))
    similarity = 2.0 * common / (len(set(wanted)) + len(set(found)))
    joined_wanted, joined_found = "".join(wanted), "".join(found)
    if joined_wanted == joined_found:
        return 1.0
    if min(len(joined_wanted), len(joined_found)) >= 5:  # a typo, a missing letter...
        import difflib

        ratio = difflib.SequenceMatcher(None, joined_wanted, joined_found).ratio()
        if ratio >= 0.85:
            similarity = max(similarity, ratio)
    return similarity

def match_score(subtitle_name, media):
    """Score of a subtitle name for ``media``; None when it is clearly another video.

    - another episode (different SxxEyy) or an episode for a movie: rejected;
    - another show whose name holds the one played ("Paradise PD" for "Paradise"): rejected;
    - same episode: +10; similarity of the titles (Dice, words missing and extra count): up to +4; same year: +2,
      different year: -3; common release words (1080p, WEB, group...): up to +3.
    """
    if media is None:
        return 0
    name = os.path.basename(subtitle_name or "")
    episode = parse_episode(name)
    score = 0
    if media.is_episode:
        if episode is not None:
            if episode != (media.season, media.episode):
                return None
            if media.show and other_show(name, media.show):
                return None
            score += 10
    elif episode is not None and (media.title or media.filename):
        return None  # an episode subtitle while a movie is playing
    sub_words = set(words(os.path.splitext(name)[0]))
    title = media.name_words
    if title:
        similarity = title_similarity(name, media)
        if similarity is None:  # no title to compare (name made of a few words): share of the words found
            score += round(4.0 * len(title & sub_words) / len(title))
        else:
            score += round(4.0 * similarity)
    year = parse_year(name)
    if year and media.year:
        score += 2 if year == media.year else -3
    release = media.release_words
    if release:
        score += min(3, len(release & sub_words))
    return score
