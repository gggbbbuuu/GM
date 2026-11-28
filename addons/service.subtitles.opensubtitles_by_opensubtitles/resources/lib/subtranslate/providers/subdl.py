# -*- coding: utf-8 -*-
"""SubDL (subdl.com) API, with the user's own free API key."""
from .. import languages
from .base import Provider, ProviderAuthError, ProviderError, SubtitleResult, check_server, extract_subtitle

SEARCH_URL = "https://api.subdl.com/api/v1/subtitles"
DOWNLOAD_URL = "https://dl.subdl.com"


class SubDLProvider(Provider):
    id = "subdl"
    name = "SubDL"
    requires_key = True
    color = "FFFFB74D"

    def search(self, media, langs):
        key = (self.config.get("api_key") or "").strip()
        if not key:
            raise ProviderAuthError("SubDL: no API key configured")
        params = {"api_key": key, "subs_per_page": 30,
                  "languages": ",".join(sorted({l.split("-")[0].upper() for l in langs})),
                  "type": "tv" if media.is_episode else "movie"}
        if media.is_episode:
            params.update({"season_number": media.season, "episode_number": media.episode})
        if media.imdb:
            params["imdb_id"] = media.imdb
        elif media.tmdb:
            params["tmdb_id"] = media.tmdb
        else:
            params["film_name"] = media.show if media.is_episode else media.title
            if media.year and not media.is_episode:
                params["year"] = media.year
        resp = self.http.get(SEARCH_URL, params=params)
        check_server(resp, "SubDL")
        try:
            data = resp.json()
        except ValueError:
            raise ProviderError("SubDL: HTTP %d" % resp.status)
        if resp.status in (401, 403) or (data.get("status") is False and "auth" in str(data).lower()):
            raise ProviderAuthError("SubDL: invalid API key")
        if resp.status != 200 or data.get("status") is False:
            if "not found" in str(data.get("error", "")).lower():
                return []
            raise ProviderError("SubDL: %s" % (data.get("error") or resp.status))
        results = []
        for sub in data.get("subtitles") or []:
            url = sub.get("url")
            if not url:
                continue
            lang = languages.normalize(sub.get("language")) or languages.normalize(sub.get("lang"))
            if media.is_episode and sub.get("episode") not in (None, "", media.episode) and not sub.get("full_season"):
                continue
            results.append(SubtitleResult(self.id, url, lang, sub.get("release_name") or sub.get("name"),
                                          sub.get("hi"), sub.get("downloads"), sub.get("name")))
        return results

    def download(self, result, media=None):
        resp = self.http.get(DOWNLOAD_URL + result.ref, headers={"Accept": "*/*"})
        check_server(resp, "SubDL")
        if resp.status != 200:
            raise ProviderError("SubDL: download failed (HTTP %d)" % resp.status)
        return extract_subtitle(resp.body, media)
