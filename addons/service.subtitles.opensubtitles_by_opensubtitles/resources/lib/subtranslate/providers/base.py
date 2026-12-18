# -*- coding: utf-8 -*-
"""Online subtitle providers: common classes."""
import io
import os

from .. import languages, matching


class ProviderError(Exception):
    code = "provider_error"


class ProviderAuthError(ProviderError):
    """Missing or invalid key / account."""

    code = "auth_error"


class ProviderAccountRequired(ProviderAuthError):
    """The source needs the user's (free) account to download."""

    code = "account_required"


class ProviderQuotaError(ProviderError):
    """Download quota exhausted."""

    code = "quota_error"


class ProviderUnavailable(ProviderError):
    """Site unreachable or down (shown as N/A)."""

    code = "unavailable"


class ProviderNotApplicable(ProviderError):
    """The source cannot search this video (``reason``: code shown to the user)."""

    code = "not_applicable"

    def __init__(self, reason):
        ProviderError.__init__(self, reason)
        self.reason = reason


REQUEST_TIMEOUT = 8  # seconds per request: a slow source must not hold the whole list


def check_server(resp, name):
    """Raise ProviderUnavailable for server-side failures (HTTP 5xx, Cloudflare...)."""
    if resp.status >= 500 or resp.status in (408, 520, 521, 522, 523, 524):
        raise ProviderUnavailable("%s: HTTP %d" % (name, resp.status))


class SubtitleResult(object):
    """One subtitle found online."""

    def __init__(self, provider, ref, language, release, hearing_impaired=False, downloads=0, name=""):
        self.provider = provider  # provider id
        self.ref = str(ref)  # what the provider needs to download it
        self.language = languages.normalize(language) or language
        self.release = release or name or ""
        self.hearing_impaired = bool(hearing_impaired)
        self.downloads = int(downloads or 0)
        self.name = name or self.release
        self.score = 0
        self.sync = False  # release matches the video exactly
        self.com_ref = ""  # OpenSubtitles.org results: the same release on OpenSubtitles.com, if found there too
        self.hash_match = False  # 2026-12-16: found by the fingerprint of the video file (BSPlayer, OpenSubtitles)

    def __repr__(self):
        return "SubtitleResult(%s, %s, %r)" % (self.provider, self.language, self.release)


class Provider(object):
    id = "base"
    name = "Base"
    requires_key = False
    tv_only = False
    color = "FFFFFFFF"  # colour of the source name in Kodi lists (AARRGGBB)
    auto_disable = False  # fragile source: switched off after repeated failures (kodi/health.py)
    target = None  # target language of the search, given by the caller (sources for one language only use it)

    def __init__(self, config=None, http=None):
        from ..http import HttpClient

        self.config = config or {}
        self.http = http or HttpClient(timeout=REQUEST_TIMEOUT)

    def applicable(self, media):
        """Can this provider search for ``media``? (e.g. TV-only sources for movies)"""
        return not (self.tv_only and not media.is_episode)

    def not_applicable_reason(self, media):
        """Code of the reason shown when ``applicable`` is False."""
        return "movie"

    @property
    def configured(self):
        return not self.requires_key or bool((self.config.get("api_key") or "").strip())

    def search(self, media, langs):
        """List of SubtitleResult for ``media`` (MediaRef) in languages ``langs``."""
        raise NotImplementedError

    def download(self, result, media=None):
        """Raw subtitle bytes (an archive is unpacked)."""
        raise NotImplementedError

    def test(self):
        media = matching.MediaRef(show="Breaking Bad", title="Cat's in the Bag...", season=1, episode=2,
                                  year=2008, imdb="tt0903747", tvdb="81189")
        return len(self.search(media, ["en"]))


def extract_subtitle(data, media=None):
    """Return the subtitle bytes of ``data``, unpacking a ZIP archive if needed.

    SRT files are preferred; ASS/SSA/VTT files are accepted (converted later).
    """
    if not data.startswith(b"PK"):
        return data
    import zipfile  # 0.40.5~beta2: only when a subtitle is downloaded

    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipfile:
        raise ProviderError("invalid archive")
    from ..formats import EXTENSIONS

    files = [i for i in archive.infolist() if not i.is_dir()]
    entries = [i for i in files if i.filename.lower().endswith(".srt")]
    entries = entries or [i for i in files if i.filename.lower().endswith(EXTENSIONS)]
    if not entries:
        raise ProviderError("no subtitle file in the archive")

    def rank(info):
        score = matching.match_score(info.filename, media) if media is not None else 0
        return (score is not None, score or 0, info.file_size)

    best = max(entries, key=rank)
    return archive.read(best)


def base_name(path):
    return os.path.basename(path or "")
