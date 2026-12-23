# -*- coding: utf-8 -*-
"""SubzTV: Greek subtitles from greeksubs.net (movies and series), no account and no key.

There is no official API: the page of a title, found by its IMDb id (``/view/<imdb>``) or, without one,
by the search of the site (``/search/<title>/movies|tv``), lists the subtitles; for a series the page of the episode is found in the links of the series page. A page
carries a code (``secCode``) and sets a session cookie, both needed to download and good for one download.
Only Greek is offered. If the site changes, the source is shown as unavailable (and switched off
after repeated failures) while the others still work.
"""
import html
import json
import os
import re
import threading
from urllib.parse import quote_plus

from .. import languages, matching
from .base import (
    Provider,
    ProviderError,
    ProviderNotApplicable,
    SubtitleResult,
    check_server,
    extract_subtitle,
)

BASE_URL = "https://greeksubs.net"
HEADERS = {"Accept": "text/html,application/xhtml+xml,*/*", "Accept-Language": "el,en;q=0.8",
           "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                         "Chrome/124.0 Safari/537.36"}

_SEC_RE = re.compile(r'<input[^>]*id="secCode"[^>]*>', re.I)
_VALUE_RE = re.compile(r'value="([^"]*)"', re.I)
_ROW_RE = re.compile(r"<tr>(.*?)</tr>", re.S | re.I)
_ID_RE = re.compile(r"""downloadMe\(['"]([\w-]+)['"]\)""")
_COUNT_RE = re.compile(r'class="label[^"]*"[^>]*>\s*([\d.,]+)\s*<')
_CELL_RE = re.compile(r"<td>([^<]*)</td>", re.I)
_SESSION_RE = re.compile(r"PHPSESSID=([^;\s]+)")
_EPISODE_ANY = re.compile(r"-season-\d+-episode-\d+", re.I)
_HREF_RE = re.compile(r'href="(https://greeksubs\.net/view/([^"/]+)/[^"]*)"')
_TOOLTIP_RE = re.compile(r'movie-title-tooltip"[^>]*>\s*<div[^>]*>\s*([^<>]+?)\s*</div>')
_ID_OK_RE = re.compile(r"^(?:tt\d+|greekmtdb:\d+)$")  # IMDb id, or the identifier of the site
_FLAG_RE = re.compile(r'<img[^>]*\balt="(\w{2})"')
_YEAR_RE = re.compile(r"greeksubs\.net/year/(\d{4})")


def _text(resp):
    """The site declares UTF-8 but has served Windows-1253: strict UTF-8 first, then Greek."""
    try:
        return resp.body.decode("utf-8")
    except UnicodeDecodeError:
        return resp.body.decode("cp1253", "replace")


def _count(text):
    try:
        return int(re.sub(r"[.,]", "", text))
    except (TypeError, ValueError):
        return 0


class SubzTVProvider(Provider):
    id = "subztv"
    name = "SubzTV"
    color = "FF64B5F6"
    auto_disable = True  # scraped site: switched off after repeated failures, tried again later

    def applicable(self, media):
        return bool(media.imdb) or bool(self._title(media))

    def not_applicable_reason(self, media):
        return "no_imdb"

    def _get(self, url, referer=None, session=None):
        headers = dict(HEADERS)
        if referer:
            headers["Referer"] = referer
        if session:
            headers["Cookie"] = "PHPSESSID=%s" % session
        resp = self.http.get(url, headers=headers)
        check_server(resp, "SubzTV")
        return resp

    def _page(self, url):
        """``(html, session id)`` of a page, ``(None, None)`` when the site does not know it."""
        cache = getattr(self, "_cache", None)
        if cache is not None and url in cache:
            return cache[url]
        resp = self._get(url)
        if resp.status == 404:
            return None, None
        if resp.status != 200:
            raise ProviderError("SubzTV: HTTP %d" % resp.status)
        session = ""
        for cookie in getattr(resp, "cookies", None) or []:
            found = _SESSION_RE.search(cookie)
            if found:
                session = found.group(1)
        if cache is not None:
            cache[url] = (_text(resp), session)
        return _text(resp), session

    @staticmethod
    def _absolute(link):
        link = html.unescape(link)
        return link if link.startswith("http") else BASE_URL + "/" + link.lstrip("/")

    def _episode_url(self, page, media):
        # the number must end the address: "episode-1" is also the start of "episode-11"
        wanted = re.compile(r'href="([^"]*-season-%d-episode-%d)(?!\d)"' % (media.season, media.episode), re.I)
        found = wanted.search(page)
        return self._absolute(found.group(1)) if found else None

    def _pack_url(self, page, media):
        """Page of the complete pack of the season (one archive with every episode), when there is one."""
        wanted = re.compile(r'href="([^"]*/view/[^"]*season-%d(?!\d)[^"]*(?:complete[-_]pack|season[-_]pack)[^"]*)"'
                            % media.season, re.I)
        found = wanted.search(page)
        return self._absolute(found.group(1)) if found else None

    def _title(self, media):
        title = (media.show if media.is_episode else media.title) or ""
        return re.sub(r"\s*[(\[]\s*(?:19|20)\d\d\s*[)\]]\s*$", "", title).strip()

    def _title_variants(self, media):
        """``[(title, year)]`` to try: the title as it is ("Blade Runner 2049", "Wonder Woman 1984"), then, when it
        ends with a year ("By Any Means 2026", as some add-ons give it), without it."""
        title = self._title(media)
        variants = [(title, media.year)]
        found = re.match(r"^(.+?)[\s.\-_]+((?:19|20)\d\d)$", title)
        if found and int(found.group(2)) <= 2035:
            variants.append((found.group(1).strip(), media.year or int(found.group(2))))
        return variants

    @staticmethod
    def _norm(name):
        """Comparable form of a title: no case, article, "(S01 - S05)" suffix, punctuation or entities."""
        name = html.unescape(name or "")
        name = re.sub(r"\s*\([^)]*\)\s*$", "", name)
        name = re.sub(r"^(the|a|an)\s+", "", name.strip().lower())
        return re.sub(r"[\W_]+", "", name)

    def _cards(self, keyword, kind=""):
        """``[(id, address, title shown on the card)]`` of the site's search (``kind``: movies, tv or all)."""
        resp = self._get("%s/search/%s%s" % (BASE_URL, quote_plus(keyword), "/" + kind if kind else ""))
        if resp.status != 200:
            return []
        cards = []
        for block in _text(resp).split('<a class="group')[1:]:
            link = _HREF_RE.search(block)
            name = _TOOLTIP_RE.search(block)
            if link and name:
                cards.append((link.group(2), link.group(1), html.unescape(name.group(1))))
        return cards

    @staticmethod
    def _parallel(func, items):
        """``func(item)`` for every item, at the same time (the site answers a search in 1-2 seconds: one after
        the other they would use the whole time given to a source). An error is raised only when none worked."""
        results = [None] * len(items)
        errors = []

        def run(index, item):
            try:
                results[index] = func(item)
            except Exception as err:  # noqa
                errors.append(err)

        threads = [threading.Thread(target=run, args=(i, item)) for i, item in enumerate(items)]
        for thread in threads:
            thread.daemon = True
            thread.start()
        for thread in threads:
            thread.join()
        if errors and all(r is None for r in results):
            raise errors[0]
        return results

    def _by_title(self, media):
        """Pages of the site for a video without (known) IMDb id, found with the site's search.

        The site searches literally ("The Matrix" finds nothing, "Matrix" the film): the title is tried as it
        is, then without its article. The cards are matched on the title they show (so "Ocean's Eleven"
        matches). The general search is used first: it also lists the titles that only have an identifier of the
        site's own (``greekmtdb:<number>``); the list of movies / series comes next, when it found nothing. Movies:
        when several (remakes), the year of the video (links ``/year/<year>`` of their page, one year of
        tolerance) keeps the right one. Series: the series pages (several shows can share a name, "The Office").
        All the searches of a round are sent together."""
        kind = "tv" if media.is_episode else "movies"
        wanted = []  # (normalised title, year, keywords)
        for title, year in self._title_variants(media):
            norm = self._norm(title)
            if not norm:
                continue
            keywords = [title]
            bare = re.sub(r"^(the|a|an)\s+", "", title, flags=re.I)
            if bare and bare != title:
                keywords.append(bare)
            wanted.append((norm, year, keywords))
        if not wanted:
            return []
        for lookup in ("", kind):  # the general search, then the list of the kind
            queries = []
            for _norm, _year, keywords in wanted:
                for keyword in keywords:
                    if (keyword, lookup) not in queries:
                        queries.append((keyword, lookup))
            answers = dict(zip(queries, self._parallel(lambda q: self._cards(q[0], q[1]), queries)))
            for norm, year, keywords in wanted:
                found = []
                for keyword in keywords:
                    for ident, link, name in answers.get((keyword, lookup)) or []:
                        if not _ID_OK_RE.match(ident) or ident in [f[0] for f in found] or "| season" in name.lower():
                            continue  # season packs and episodes come from the series page
                        if self._norm(name) == norm:
                            found.append((ident, link))
                    if found:
                        break
                if found:
                    return self._by_year(found[:4], media, year)
        return []

    def _by_year(self, found, media, year):
        """Remakes with the same title: the one whose page lists the year of the video (+/- 1)."""
        if len(found) > 1 and not media.is_episode and year:
            pages = self._parallel(lambda item: self._page(item[1]), found)
            keep = []
            for item, page in zip(found, pages):
                years = [int(y) for y in _YEAR_RE.findall((page or (None, None))[0] or "")]
                if any(abs(y - year) <= 1 for y in years):
                    keep.append(item)
            found = keep or found
        return [link for _ident, link in found]

    def search(self, media, langs):
        if not self.applicable(media):
            raise ProviderNotApplicable(self.not_applicable_reason(media))
        # Greek subtitles only, and only when Greek is the language of the translation (the target): not as one
        # of Kodi's download languages nor as a source language. No request otherwise.
        target = self.target or (langs[0] if langs else None)
        if not target or not languages.same_language("el", target):
            raise ProviderNotApplicable("greek_only")
        self._cache = {}
        results = []
        if media.imdb:
            results = self._collect("%s/view/%s" % (BASE_URL, media.imdb), media)
        if not results and self._title(media):  # no IMDb id, or unknown to the site: by title
            urls = self._by_title(media)
            collected = self._parallel(lambda url: self._collect(url, media, packs=len(urls) == 1, by_title=True), urls) if urls else []
            for found in collected:
                results.extend(found or [])
        return results

    def _collect(self, url, media, packs=True, by_title=False):
        page, session = self._page(url)
        if page is None:
            return []
        pages = [(url, page, session, False)]
        if media.is_episode:
            link = self._episode_url(page, media)
            pack = self._pack_url(page, media) if packs else None
            pages = []
            if link:
                episode_page, episode_session = self._page(link)
                if episode_page is not None:
                    pages.append((link, episode_page, episode_session, False))
            elif not by_title and not _EPISODE_ANY.search(page):
                # the IMDb id is the one of the episode itself (never for a page found by its title: a film
                # with the name of the series has no episodes)
                pages.append((url, page, session, False))
            if pack:
                pack_page, pack_session = self._page(pack)
                if pack_page is not None:
                    pages.append((pack, pack_page, pack_session, True))
        results = []
        for page_url, text, page_session, is_pack in pages:
            results.extend(self._rows(page_url, text, page_session, is_pack))
        return results

    def _rows(self, url, page, session, is_pack):
        sec = _SEC_RE.search(page)
        code = _VALUE_RE.search(sec.group(0)) if sec else None
        if not code:
            return []
        results = []
        body = page[page.find("<tbody"):] if "<tbody" in page else page
        for row in _ROW_RE.findall(body):
            ident = _ID_RE.search(row)
            if not ident:
                continue
            flag = _FLAG_RE.search(row)
            if flag and flag.group(1).lower() != "el":
                continue  # another language
            cells = [html.unescape(c).replace("\\'", "'").strip() for c in _CELL_RE.findall(row)]
            names = [c for c in cells if c and not c.isdigit()]
            name = names[-1] if names else ident.group(1)
            count = _COUNT_RE.search(row)
            ref = json.dumps({"id": ident.group(1), "page": url, "pack": is_pack})
            results.append(SubtitleResult(self.id, ref, "el", name, False, _count(count.group(1)) if count else 0,
                                          name))
        return results

    def _file(self, data):
        """The file of a subtitle. The code of a page and its session cookie serve one download only (afterwards
        the site answers with its home page): both are asked again, from the page of the subtitle, each time."""
        self._cache = None
        page, session = self._page(data["page"])
        sec = _SEC_RE.search(page or "")
        code = _VALUE_RE.search(sec.group(0)) if sec else None
        if not code:
            raise ProviderError("SubzTV: no download code on the page of the subtitle")
        url = "%s/dll/%s/0/%s" % (BASE_URL, data["id"], code.group(1))
        resp = self._get(url, referer=data["page"], session=session)
        if resp.status != 200:
            raise ProviderError("SubzTV: download failed (HTTP %d)" % resp.status)
        body = resp.body
        if b"<input" in body[:4000].lower() and b'name="uid"' in body.lower():
            body = self._confirm(url, dict(data, session=session), body)
        return body

    @staticmethod
    def _is_page(body):
        start = body[:1000].lstrip().lower()
        return start.startswith(b"<!doctype html") or start.startswith(b"<html")

    def download(self, result, media=None):
        data = json.loads(result.ref)
        body = self._file(data)
        if self._is_page(body):  # code refused: one more try with a new one
            body = self._file(data)
        if self._is_page(body):
            raise ProviderError("SubzTV: the site answered with a page instead of the subtitle")
        if body[:4] == b"Rar!":
            body = self._unrar(body, media, data.get("pack"))  # one subtitle, also out of a season pack
        elif data.get("pack"):
            body = self._from_pack(body, media)
        return extract_subtitle(body, media)

    @staticmethod
    def _from_pack(body, media):
        """The episode asked for, inside the archive of a whole season (never another episode)."""
        import io
        import zipfile

        if not body.startswith(b"PK") or media is None or not media.is_episode:
            raise ProviderError("SubzTV: season pack not usable here")
        try:
            archive = zipfile.ZipFile(io.BytesIO(body))
        except zipfile.BadZipfile:
            raise ProviderError("SubzTV: invalid archive")
        wanted = (media.season, media.episode)
        entries = [i for i in archive.infolist() if not i.is_dir()
                   and i.filename.lower().endswith((".srt", ".sub", ".ass", ".ssa", ".vtt"))
                   and matching.parse_episode(i.filename) == wanted]
        if not entries:
            raise ProviderError("SubzTV: this episode is not in the season pack")
        return archive.read(max(entries, key=lambda i: i.file_size))

    def _confirm(self, url, data, body):
        """Old behaviour of the site: a small form (uid, output) to send back to get the file."""
        text = body.decode("utf-8", "replace")

        def field(name):
            found = re.search(r'<input[^>]*name="%s"[^>]*value="([^"]*)"' % name, text, re.I)
            return found.group(1) if found else ""

        form = {"langcode": "el", "uid": field("uid"), "output": field("output").lower(), "dll": "1"}
        headers = dict(HEADERS, Referer=url, Origin=BASE_URL)
        if data.get("session"):
            headers["Cookie"] = "PHPSESSID=%s" % data["session"]
        resp = self.http.post(url, form=form, headers=headers)
        check_server(resp, "SubzTV")
        if resp.status != 200:
            raise ProviderError("SubzTV: download failed (HTTP %d)" % resp.status)
        return resp.body

    def _unrar(self, body, media=None, pack=False):
        """RAR archives are opened with Kodi's archive support (vfs.libarchive), not available outside Kodi."""
        try:
            import xbmcvfs
        except ImportError:
            raise ProviderError("SubzTV: RAR archive not supported here")
        import tempfile

        if pack and (media is None or not media.is_episode):
            raise ProviderError("SubzTV: season pack not usable here")
        folder = tempfile.mkdtemp(prefix="subztv_")
        path = os.path.join(folder, "sub.rar")
        try:
            with open(path, "wb") as handle:
                handle.write(body)
            from urllib.parse import quote

            root = "archive://%s/" % quote(path.replace("\\", "/"), safe="")
            # 2026-12-23 (user report: a season pack with its episodes in a folder): the folders are read too
            found, pending, listed = [], [""], False
            while pending and len(found) + len(pending) < 500:
                inside = pending.pop(0)
                dirs, files = xbmcvfs.listdir(root + inside)
                listed = listed or bool(dirs or files)
                pending += [inside + d + "/" for d in dirs]
                found += [inside + f for f in files]
            if not listed:
                raise ProviderError("SubzTV: RAR archive could not be read (vfs.libarchive missing?)")
            names = [f for f in found if f.lower().endswith((".srt", ".sub", ".ass", ".ssa", ".vtt"))]
            if not names:
                raise ProviderError("SubzTV: no subtitle file in the RAR archive")
            if pack:  # only the episode asked for, never another one
                wanted = (media.season, media.episode)
                names = [n for n in names if matching.parse_episode(n.split("/")[-1]) == wanted]
                if not names:
                    raise ProviderError("SubzTV: this episode is not in the season pack")
            if media is not None:
                names.sort(key=lambda n: (matching.match_score(n, media) is not None,
                                          matching.match_score(n, media) or 0), reverse=True)
            handle = xbmcvfs.File(root + names[0])
            try:
                return bytes(handle.readBytes())
            finally:
                handle.close()
        finally:
            try:
                os.remove(path)
                os.rmdir(folder)
            except OSError:
                pass

    def test(self):
        media = matching.MediaRef(title="Dune", year=2021, imdb="tt1160419")
        return len(self.search(media, ["el"]))
