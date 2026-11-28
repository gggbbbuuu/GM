# -*- coding: utf-8 -*-
"""SubSource (subsource.net) official API, with the user's own free API key.

Large catalogue of movies and series, built by the former Subscene community.
Search: title (by IMDb id, else by name; a series has one entry per season),
then its subtitles, one request per language (sent at the same time). Downloads are ZIP archives.
"""
import threading

from .. import languages, matching
from .base import (
    Provider,
    ProviderAuthError,
    ProviderError,
    ProviderQuotaError,
    SubtitleResult,
    check_server,
    extract_subtitle,
)

BASE_URL = "https://api.subsource.net/api/v1"

# SubTranslate code -> SubSource language name (lower case, as the API expects).
_NAMES = {
    "pt-BR": "brazilian_portuguese", "pt-PT": "portuguese", "zh-CN": "chinese_bg_code",
    "zh-TW": "chinese_bg_code", "fa": "farsi_persian", "nb": "norwegian", "tl": "tagalog",
}
_CODES = {"brazilian_portuguese": "pt-BR", "chinese_bg_code": "zh-CN", "farsi_persian": "fa",
          "big_5_code": "zh-TW"}


def language_name(code):
    """SubSource name of a SubTranslate language code, or None."""
    lang = languages.get(code)
    if lang is None:
        return None
    return _NAMES.get(lang.code, lang.name_en.split(" (")[0].lower().replace(" ", "_"))


def language_code(name):
    key = (name or "").strip().lower().replace(" ", "_")
    return _CODES.get(key) or languages.normalize(key.replace("_", " ")) or languages.normalize(key)


class SubSourceProvider(Provider):
    id = "subsource"
    name = "SubSource"
    requires_key = True
    color = "FFBA68C8"

    def _get(self, path, params=None):
        key = (self.config.get("api_key") or "").strip()
        if not key:
            raise ProviderAuthError("SubSource: no API key configured")
        resp = self.http.get(BASE_URL + path, params=params,
                             headers={"X-API-Key": key, "Accept": "application/json, */*"})
        check_server(resp, "SubSource")
        if resp.status in (401, 403):
            raise ProviderAuthError("SubSource: invalid API key")
        if resp.status == 429:
            raise ProviderQuotaError("SubSource: request limit reached, try again later")
        if resp.status == 404:
            return None
        if resp.status != 200:
            raise ProviderError("SubSource: HTTP %d" % resp.status)
        return resp

    def _json(self, path, params):
        resp = self._get(path, params)
        if resp is None:
            return {}
        try:
            data = resp.json()
        except ValueError:
            raise ProviderError("SubSource: unexpected answer")
        if isinstance(data, dict) and data.get("success") is False:
            return {}
        return data if isinstance(data, dict) else {"data": data}

    def _find_title(self, media):
        """SubSource ``movieId`` of the movie (or of the season), or None."""
        season = media.season if media.is_episode else None
        name = media.show if media.is_episode else media.title
        attempts = []
        if media.imdb:
            attempts.append(({"searchType": "imdb", "imdb": media.imdb}, False))
        if name:
            attempts.append(({"searchType": "text", "q": name.lower()}, True))
        for params, check_name in attempts:
            if season is not None:
                params["season"] = season
            items = self._json("/movies/search", params).get("data") or []
            best = self._pick(items, media, name, season, check_name)
            if best is not None:
                return best
        return None

    @staticmethod
    def _pick(items, media, name, season, check_name):
        wanted = set(matching.words(name))
        for item in items:
            if not isinstance(item, dict) or item.get("movieId") is None:
                continue
            if season is not None and item.get("season") not in (None, "", season, str(season)):
                continue
            if check_name and wanted:
                titles = set(matching.words(item.get("title"))) | set(matching.words(item.get("alternateTitle")))
                if not wanted <= titles:
                    continue
                try:
                    year = int(item.get("releaseYear") or 0)
                except (TypeError, ValueError):
                    year = 0
                if media.year and year and not media.is_episode and abs(year - media.year) > 1:
                    continue
            return item["movieId"]
        return None

    def search(self, media, langs):
        movie_id = self._find_title(media)
        if movie_id is None:
            return []
        names = []
        for code in langs:
            name = language_name(code)
            if name and name not in names:
                names.append(name)
        # One request per language, all at the same time.
        answers = {}

        def fetch(name):
            params = {"movieId": movie_id, "language": name, "limit": 100}
            if media.is_episode:
                params.update({"seasonNumber": media.season, "episodeNumber": media.episode})
            try:
                answers[name] = self._json("/subtitles", params).get("data") or []
            except Exception as err:
                answers[name] = err

        threads = [threading.Thread(target=fetch, args=(name,)) for name in names]
        for thread in threads:
            thread.daemon = True
            thread.start()
        for thread in threads:
            thread.join()
        results = []
        for name in names:
            items = answers.get(name, [])
            if isinstance(items, Exception):
                raise items
            for item in items:
                result = self._result(item, name, media)
                if result is not None:
                    results.append(result)
        return results

    def _result(self, item, requested, media):
        if not isinstance(item, dict) or item.get("subtitleId") is None:
            return None
        releases = item.get("releaseInfo") or []
        if isinstance(releases, str):
            releases = [releases]
        releases = [r for r in releases if r]
        if media.is_episode:
            found = [matching.parse_episode(r) for r in releases]
            found = [f for f in found if f]
            if found and (media.season, media.episode) not in found:
                return None  # another episode (season packs are kept)
        commentary = (item.get("commentary") or "").lower()
        hearing_impaired = bool(item.get("hearingImpaired")) or any(
            tag in commentary for tag in ("hearing impaired", "sdh"))
        language = language_code(item.get("language")) or language_code(requested)
        release = releases[0] if releases else ""
        return SubtitleResult(self.id, item["subtitleId"], language, release, hearing_impaired,
                              item.get("downloads") or item.get("downloadCount") or 0, release)

    def download(self, result, media=None):
        resp = self._get("/subtitles/%s/download" % result.ref)
        if resp is None:
            raise ProviderError("SubSource: subtitle not found")
        return extract_subtitle(resp.body, media)
