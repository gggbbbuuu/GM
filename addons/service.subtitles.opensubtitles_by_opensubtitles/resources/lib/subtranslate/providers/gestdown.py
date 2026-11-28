# -*- coding: utf-8 -*-
"""Addic7ed subtitles (TV series) through the open Gestdown API (no account)."""
try:
    from urllib.parse import quote
except ImportError:  # pragma: no cover
    raise

from .. import languages, matching
from .base import Provider, ProviderError, SubtitleResult, check_server

BASE_URL = "https://api.gestdown.info"
_NAMES = {"pt-BR": "Portuguese (Brazilian)", "zh-CN": "Chinese (Simplified)", "zh-TW": "Chinese (Traditional)",
          "nb": "Norwegian"}


class GestdownProvider(Provider):
    id = "gestdown"
    name = "Addic7ed"
    tv_only = True
    color = "FF81C784"

    def _show_id(self, media):
        resp = self.http.get(BASE_URL + "/shows/search/" + quote(media.show))
        check_server(resp, "Addic7ed")
        if resp.status == 404:
            return None
        if resp.status != 200:
            raise ProviderError("Gestdown: HTTP %d" % resp.status)
        shows = resp.json().get("shows") or []
        if media.tvdb:
            for show in shows:
                if str(show.get("tvDbId")) == media.tvdb:
                    return show["id"]
        wanted = set(matching.words(media.show))
        for show in shows:
            if set(matching.words(show.get("name"))) == wanted:
                return show["id"]
        return shows[0]["id"] if shows else None

    def search(self, media, langs):
        if not media.is_episode or not media.show:
            return []
        show_id = self._show_id(media)
        if not show_id:
            return []
        results = []
        for lang in langs:
            entry = languages.get(lang)
            name = _NAMES.get(entry.code if entry else lang, entry.name_en if entry else lang)
            url = "%s/subtitles/get/%s/%d/%d/%s" % (BASE_URL, show_id, media.season, media.episode, quote(name))
            resp = self.http.get(url)
            if resp.status in (404, 423):  # unknown episode / being refreshed
                continue
            check_server(resp, "Addic7ed")
            if resp.status != 200:
                raise ProviderError("Gestdown: HTTP %d" % resp.status)
            for sub in resp.json().get("matchingSubtitles") or []:
                if not sub.get("completed", True) or not sub.get("downloadUri"):
                    continue
                release = "%s.S%02dE%02d.%s" % (media.show.replace(" ", "."), media.season, media.episode,
                                                (sub.get("version") or "").replace(" ", "."))
                results.append(SubtitleResult(self.id, sub["downloadUri"], entry.code if entry else lang, release,
                                              sub.get("hearingImpaired"), sub.get("downloadCount")))
        return results

    def download(self, result, media=None):
        resp = self.http.get(BASE_URL + result.ref, headers={"Accept": "*/*"})
        check_server(resp, "Addic7ed")
        if resp.status != 200:
            raise ProviderError("Addic7ed: download failed (HTTP %d)" % resp.status)
        return resp.body
