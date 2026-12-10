# -*- coding: utf-8 -*-
"""Addic7ed subtitles (TV series) through the open Gestdown API (no account)."""
import re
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
                # 2026-12-08 (user's photo: a name of ten versions in a row): Addic7ed gives every version the subtitle
                # suits, separated by commas; the one closest to the video is kept (its sync icon is then right too)
                version = _best_version(sub.get("version") or "", media)
                release = "%s.S%02dE%02d.%s" % (re.sub(r"[^\w]+", ".", media.show).strip("."), media.season,
                                                media.episode, version.replace(" ", "."))
                results.append(SubtitleResult(self.id, sub["downloadUri"], entry.code if entry else lang, release,
                                              sub.get("hearingImpaired"), sub.get("downloadCount")))
        return results

    def download(self, result, media=None):
        resp = self.http.get(BASE_URL + result.ref, headers={"Accept": "*/*"})
        check_server(resp, "Addic7ed")
        if resp.status != 200:
            raise ProviderError("Addic7ed: download failed (HTTP %d)" % resp.status)
        return resp.body


def _best_version(text, media):
    """The version of ``text`` ("AMZN.WEB-DL.720p-FLUX, WEB.1080p-ETHEL, ...") closest to the video's name."""
    versions = [v.strip(" .") for v in re.split(r"\s*,\s*", text) if v.strip(" .")]
    if not versions:
        return ""
    wanted = getattr(media, "release_words", None) or set()
    if not wanted:
        return versions[0]
    return max(versions, key=lambda v: len(wanted & set(matching.words(v))))  # (the first one on a tie)
