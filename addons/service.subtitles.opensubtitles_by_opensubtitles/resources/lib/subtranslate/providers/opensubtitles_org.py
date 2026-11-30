# -*- coding: utf-8 -*-
"""OpenSubtitles.org through its old REST interface (rest.opensubtitles.org), no account.

It works with the public "TemporaryUserAgent" identifier, meant for testing: it
may be blocked one day. That is why this source is switched off automatically
after repeated failures (see ``kodi/health.py``) and tried again later.
The files are real subtitles with advertising lines added by the site ("become
VIP member..."): those lines are removed.
"""
import re
import threading
from urllib.parse import quote

from .. import encoding, languages, subtitle
from .base import Provider, ProviderError, SubtitleResult, check_server, extract_subtitle

SEARCH_URL = "https://rest.opensubtitles.org/search/"
HEADERS = {"X-User-Agent": "TemporaryUserAgent", "Accept": "application/json"}
# Languages the site knows under another code than ISO 639-2/B: a search for "gre" finds nothing.
SITE_CODES = {"el": "ell"}

# Lines added by the site to the subtitles (advertising, credits of the site).
AD_RE = re.compile(r"opensubtitles|osdb\.|advertise your product|become (a )?vip member|"
                   r"devenez membre vip|membre vip pour", re.I)


def strip_ads(data):
    """Subtitle bytes without the cues containing the site's advertising (other formats unchanged)."""
    text, _ = encoding.decode(data)
    try:
        cues = subtitle.parse_srt(text)
    except subtitle.SubtitleError:
        return data
    kept = [c for c in cues if not AD_RE.search(c.text)]
    if len(kept) == len(cues) or not kept:
        return data
    return subtitle.compose_srt(kept).encode("utf-8")


class OpenSubtitlesOrgProvider(Provider):
    id = "opensubtitles_org"
    name = "OpenSubtitles.org"
    color = "FFA1887F"
    auto_disable = True  # switched off after repeated failures, tried again later

    def applicable(self, media):
        return bool(media.imdb) or bool(media.show or media.title)

    def _query(self, path):
        resp = self.http.get(SEARCH_URL + path, headers=HEADERS)
        check_server(resp, "OpenSubtitles.org")
        if resp.status in (401, 403, 429):
            raise ProviderError("OpenSubtitles.org: refused (HTTP %d)" % resp.status)
        if resp.status != 200:
            raise ProviderError("OpenSubtitles.org: HTTP %d" % resp.status)
        try:
            data = resp.json()
        except ValueError:
            raise ProviderError("OpenSubtitles.org: unexpected answer")
        if not isinstance(data, list):
            raise ProviderError("OpenSubtitles.org: unexpected answer")
        return data

    def _path(self, media, code):
        parts = []
        if media.is_episode:
            parts.append("episode-%d" % media.episode)
        if media.imdb:
            parts.append("imdbid-%s" % media.imdb[2:])  # with its leading zeros (else: redirect)
        else:
            name = (media.show if media.is_episode else media.title).lower()
            parts.append("query-%s" % quote(name))
        if media.is_episode:
            parts.append("season-%d" % media.season)
        parts.append("sublanguageid-%s" % code)
        return "/".join(parts)  # parameters in alphabetical order, as the server expects

    def search(self, media, langs):
        codes = []
        for lang in langs:
            entry = languages.get(lang)
            code = SITE_CODES.get(entry.code, entry.iso639_2) if entry else None
            if code and code not in codes:
                codes.append(code)
        answers = {}

        def fetch(code):  # one language per request (the server refuses several)
            try:
                answers[code] = self._query(self._path(media, code))
            except Exception as err:
                answers[code] = err

        threads = [threading.Thread(target=fetch, args=(code,)) for code in codes]
        for thread in threads:
            thread.daemon = True
            thread.start()
        for thread in threads:
            thread.join()
        results = []
        for code in codes:
            items = answers.get(code, [])
            if isinstance(items, Exception):
                raise items
            for item in items:
                if item.get("SubFormat", "srt").lower() not in ("srt", "ass", "ssa", "vtt", "sub"):
                    continue
                if media.is_episode and str(item.get("SeriesEpisode")) not in ("", "0", str(media.episode)):
                    continue
                lang = languages.normalize(item.get("SubLanguageID")) or languages.normalize(item.get("ISO639"))
                release = item.get("MovieReleaseName") or item.get("SubFileName") or ""
                name = item.get("SubFileName") or release
                results.append(SubtitleResult(
                    self.id, item.get("SubDownloadLink"), lang, release.strip(),
                    str(item.get("SubHearingImpaired")) == "1", item.get("SubDownloadsCnt") or 0, name))
        return [r for r in results if r.ref]

    def download(self, result, media=None):
        resp = self.http.get(result.ref, headers={"Accept": "*/*"})
        check_server(resp, "OpenSubtitles.org")
        if resp.status != 200:
            raise ProviderError("OpenSubtitles.org: download failed (HTTP %d)" % resp.status)
        data = resp.body
        if data[:2] == b"\x1f\x8b":
            import gzip  # 0.40.5~beta2: only when a subtitle is downloaded

            data = gzip.decompress(data)
        data = extract_subtitle(data, media)
        if data.lstrip()[:1] in (b"<", b"{"):  # an HTML/JSON page instead of a subtitle (limit, block...)
            raise ProviderError("OpenSubtitles.org: no subtitle in the answer")
        return strip_ads(data)
