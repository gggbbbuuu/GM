# -*- coding: utf-8 -*-
"""BSPlayer subtitles (SOAP API, anonymous, no account).

BSPlayer finds subtitles by the video fingerprint (hash + size), not by title
or IMDb id: a search without fingerprint returns nothing. Results therefore
match the exact video file (shown as "sync").
"""
import random
import threading

from .. import languages
from ..http import NetworkError
from .base import (
    Provider,
    ProviderError,
    ProviderNotApplicable,
    ProviderUnavailable,
    SubtitleResult,
    extract_subtitle,
)

SERVERS = [1, 2, 3, 4, 5, 6, 7, 8, 101, 102, 103, 104, 105, 106, 107, 108, 109]
URL = "http://s%d.api.bsplayer-subtitles.com/v1.php"
APP_ID = "BSPlayer v2.72"
HEADERS = {"User-Agent": "BSPlayer/2.x (1022.12362)", "Content-Type": "text/xml; charset=utf-8",
           "Accept": "*/*", "Connection": "close"}
ENVELOPE = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://schemas.xmlsoap.org/soap/envelope/" '
    'xmlns:SOAP-ENC="http://schemas.xmlsoap.org/soap/encoding/" '
    'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xmlns:xsd="http://www.w3.org/2001/XMLSchema" '
    'xmlns:ns1="{url}"><SOAP-ENV:Body SOAP-ENV:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
    '<ns1:{action}>{params}</ns1:{action}></SOAP-ENV:Body></SOAP-ENV:Envelope>'
)
NO_RESULT = "402"


def _escape(text):
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


class _Answers(object):
    """2026-12-04 (user's log: "No module named 'queue'" at the start, on Kodi for Windows): a few Kodi builds lack the
    standard ``queue`` module; the answers of the servers are handed over with a condition instead."""

    def __init__(self):
        self._items = []
        self._ready = threading.Condition()

    def put(self, item):
        with self._ready:
            self._items.append(item)
            self._ready.notify()

    def get(self):
        with self._ready:
            while not self._items:
                self._ready.wait()
            return self._items.pop(0)


class BSPlayerProvider(Provider):
    id = "bsplayer"
    name = "BSPlayer"
    color = "FFE57373"
    attempts = 2  # servers asked at the same time (the first that answers is used)

    def applicable(self, media):
        return bool(getattr(media, "filehash", None) and getattr(media, "filesize", None)) or bool(
            getattr(media, "fingerprint_loader", None))

    def not_applicable_reason(self, media):
        return "no_fingerprint"

    def _call(self, url, action, params):
        body = ENVELOPE.format(url=url, action=action, params=params).encode("utf-8")
        headers = dict(HEADERS, SOAPAction='"%s#%s"' % (url, action))
        resp = self.http.request("POST", url, data=body, headers=headers)
        if resp.status >= 500:
            raise ProviderUnavailable("BSPlayer: HTTP %d" % resp.status)
        if resp.status != 200:
            raise ProviderError("BSPlayer: HTTP %d" % resp.status)
        import xml.etree.ElementTree as ET  # 0.40.5~beta2: only when BSPlayer answers

        try:
            node = ET.fromstring(resp.body.strip()).find(".//return")
        except ET.ParseError:
            raise ProviderError("BSPlayer: unexpected answer")
        if node is None:
            raise ProviderError("BSPlayer: unexpected answer")
        return node

    def _login(self, url):
        node = self._call(url, "logIn", "<username></username><password></password>"
                                        "<AppID>%s</AppID>" % APP_ID)
        if node.findtext("result") != "200" or not node.findtext("data"):
            raise ProviderError("BSPlayer: login refused (%s)" % node.findtext("status"))
        return url, node.findtext("data")

    def _session(self):
        """``(url, token)`` of the first server that answers (several asked at the same time)."""
        servers = [URL % n for n in random.sample(SERVERS, min(self.attempts, len(SERVERS)))]
        answers = _Answers()

        def attempt(url):
            try:
                answers.put((self._login(url), None))
            except Exception as err:
                answers.put((None, err))

        for url in servers:
            thread = threading.Thread(target=attempt, args=(url,))
            thread.daemon = True
            thread.start()
        errors = []
        for _ in servers:
            session, err = answers.get()
            if session:
                return session
            errors.append(err)
        refused = [e for e in errors if not isinstance(e, (NetworkError, ProviderUnavailable))]
        raise (refused or errors or [ProviderUnavailable("BSPlayer: no server available")])[0]

    def _logout(self, url, token):
        """Close the session in the background: nobody waits for it."""
        def close():
            try:  # skipped once the list is shown (STOP): Kodi would wait for this thread
                self._call(url, "logOut", "<handle>%s</handle>" % _escape(token))
            except Exception:
                pass

        thread = threading.Thread(target=close)
        thread.daemon = True
        thread.start()

    def search(self, media, langs):
        if not (getattr(media, "filehash", None) and getattr(media, "filesize", None)):
            # Fingerprint computed here, in this source's own thread: the other sources do not wait.
            loader = getattr(media, "fingerprint_loader", None)
            fingerprint = loader() if loader else None
            if not fingerprint:
                raise ProviderNotApplicable("no_fingerprint")
            media.filehash, media.filesize = fingerprint
        url, token = self._session()
        codes = []
        for lang in langs:
            entry = languages.get(lang)
            if entry and entry.iso639_2 not in codes:
                codes.append(entry.iso639_2)
        imdb = media.imdb[2:] if media.imdb else "*"
        params = ("<handle>%s</handle><movieHash>%s</movieHash><movieSize>%s</movieSize>"
                  "<languageId>%s</languageId><imdbId>%s</imdbId>"
                  % (_escape(token), media.filehash, int(media.filesize), ",".join(codes), imdb))
        try:
            node = self._call(url, "searchSubtitles", params)
        finally:
            self._logout(url, token)
        status = node.findtext("result/result")
        if status == NO_RESULT:
            return []
        if status != "200":
            raise ProviderError("BSPlayer: search failed (%s)" % status)
        results = []
        for item in node.findall("data/item"):
            link = item.findtext("subDownloadLink")
            if not link or item.findtext("subID") in (None, "", "0"):
                continue
            result = SubtitleResult(self.id, link, languages.normalize(item.findtext("subLang")),
                                    item.findtext("subName"), False, 0, item.findtext("subName"))
            result.sync = result.hash_match = True  # found by the fingerprint of this very file
            results.append(result)
        return results

    def download(self, result, media=None):
        resp = self.http.get(result.ref, headers={"User-Agent": "Mozilla/4.0 (compatible; Synapse)",
                                                 "Accept": "*/*"})
        if resp.status >= 500:
            raise ProviderUnavailable("BSPlayer: download failed (HTTP %d)" % resp.status)
        if resp.status != 200:
            raise ProviderError("BSPlayer: download failed (HTTP %d)" % resp.status)
        data = resp.body
        if data[:2] == b"\x1f\x8b":
            import gzip

            data = gzip.decompress(data)
        return extract_subtitle(data, media)

    def test(self):
        """Opens and closes an anonymous session; None means "connection OK"."""
        url, token = self._session()
        self._call(url, "logOut", "<handle>%s</handle>" % _escape(token))
        return None
