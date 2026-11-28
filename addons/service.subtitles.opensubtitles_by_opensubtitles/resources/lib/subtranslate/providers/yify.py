# -*- coding: utf-8 -*-
"""YIFY Subtitles (yifysubtitles.ch): movies, no account and no key.

There is no official API: the movie page (found by its IMDb id) lists the
subtitles; the page of a subtitle gives the link of its ZIP archive. If the
site changes, the source is shown as unavailable and the others still work.
"""
import re

from .. import languages, matching
from .base import Provider, ProviderError, ProviderNotApplicable, SubtitleResult, check_server, extract_subtitle

BASE_URL = "https://yifysubtitles.ch"
HEADERS = {"Accept": "text/html,application/xhtml+xml,*/*", "Accept-Language": "en"}

# Language names used by the site that the generic lookup does not know.
_NAMES = {"brazillian portuguese": "pt-BR", "brazilian portuguese": "pt-BR", "chinese bg code": "zh-CN",
          "big 5 code": "zh-TW", "farsi/persian": "fa", "norwegian": "nb", "serbian": "sr"}

_ROW_RE = re.compile(r'<tr data-id="\d+"[^>]*>(.*?)</tr>', re.S)
_LANG_RE = re.compile(r'<span class="sub-lang">([^<]+)</span>')
_LINK_RE = re.compile(r'href="(/subtitles/[^"]+)"[^>]*>(.*?)</a>', re.S)
_RATING_RE = re.compile(r'class="rating-cell"[^>]*>\s*<span[^>]*>(-?\d+)</span>')
_ZIP_RE = re.compile(r'href="([^"]+\.zip)"')


def language_code(name):
    key = (name or "").strip().lower()
    return _NAMES.get(key) or languages.normalize(key)


def _wanted(code, lang):
    """``code`` answers a search in ``lang`` (a regional variant asked for must match exactly)."""
    if code == lang:
        return True
    return languages.same_language(code, lang) and "-" not in lang


def _releases(html_text):
    text = re.sub(r'<span class="text-muted">[^<]*</span>', "", html_text)
    return [re.sub(r"\s+", " ", part).strip() for part in re.split(r"<br\s*/?>", text) if part.strip()]


class YifyProvider(Provider):
    id = "yify"
    name = "YIFY"
    color = "FFFFF176"

    def applicable(self, media):
        return not media.is_episode and bool(media.imdb)

    def not_applicable_reason(self, media):
        return "series" if media.is_episode else "no_imdb"

    def _get(self, path):
        resp = self.http.get(BASE_URL + path, headers=HEADERS)
        check_server(resp, "YIFY")
        if resp.status == 404:
            return None
        if resp.status != 200:
            raise ProviderError("YIFY: HTTP %d" % resp.status)
        return resp

    def search(self, media, langs):
        if not self.applicable(media):
            raise ProviderNotApplicable(self.not_applicable_reason(media))
        resp = self._get("/movie-imdb/%s" % media.imdb)
        if resp is None:
            return []  # movie unknown to the site
        wanted = set(langs)
        results = []
        for row in _ROW_RE.findall(resp.text):
            lang = _LANG_RE.search(row)
            link = _LINK_RE.search(row)
            if not lang or not link:
                continue
            code = language_code(lang.group(1))
            if not code or not any(_wanted(code, l) for l in wanted):
                continue
            releases = _releases(link.group(2)) or [link.group(1).rsplit("/", 1)[-1]]
            # The release closest to the video file is shown (several are listed per subtitle).
            words = media.release_words if media is not None else set()
            release = max(releases, key=lambda r: len(words & set(matching.words(r)))) if words else releases[0]
            hearing_impaired = "hearing" in row.lower() or 'class="hi' in row
            results.append(SubtitleResult(self.id, link.group(1), code, release, hearing_impaired, 0, release))
        return results

    def download(self, result, media=None):
        page = self._get(result.ref)
        if page is None:
            raise ProviderError("YIFY: subtitle not found")
        link = _ZIP_RE.search(page.text)
        if not link:
            raise ProviderError("YIFY: download link not found")
        url = link.group(1) if link.group(1).startswith("http") else BASE_URL + link.group(1)
        resp = self.http.get(url, headers={"Accept": "*/*", "Referer": BASE_URL + result.ref})
        check_server(resp, "YIFY")
        if resp.status != 200:
            raise ProviderError("YIFY: download failed (HTTP %d)" % resp.status)
        return extract_subtitle(resp.body, media)

    def test(self):
        media = matching.MediaRef(title="Dune", year=2021, imdb="tt1160419")
        return len(self.search(media, ["en"]))
