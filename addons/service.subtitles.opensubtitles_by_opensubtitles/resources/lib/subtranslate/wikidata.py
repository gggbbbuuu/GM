# -*- coding: utf-8 -*-
"""Original language of a film or a series from Wikidata (0.39.2~beta3, user request).

Asked only when the language of the audio being played is unknown (tracks without a language). The work is
found by its IMDb id (a film, a series or an episode: the series' language), or by its TMDB id (films only:
TMDB numbers films and series separately, and Kodi gives an episode's own id). No key; only the id is sent.
"""
import json
import logging

from . import USER_AGENT, languages
from .http import NetworkError

log = logging.getLogger("subtranslate")

URL = "https://query.wikidata.org/sparql"
# Wikimedia's policy: a user agent that says who the client is and how to reach its authors (else HTTP 429/403).
WIKIMEDIA_AGENT = "%s (https://github.com/McFL7/subtranslate)" % USER_AGENT
TIMEOUT = 8


def _query(imdb, tmdb, is_episode):
    keys = []
    if imdb and str(imdb).startswith("tt") and str(imdb)[2:].isdigit():
        keys.append('{ ?item wdt:P345 "%s" . }' % imdb)
    if tmdb and str(tmdb).isdigit() and not is_episode:
        keys.append('{ ?item wdt:P4947 "%s" . }' % tmdb)
    if not keys:
        return None
    # P364: original language of the work; an episode: the one of its series (P179); P218: ISO 639-1 code.
    return ("SELECT DISTINCT ?code WHERE { %s ?item wdt:P179?/wdt:P364 ?lang . ?lang wdt:P218 ?code . }"
            % " UNION ".join(keys))


class NotReached(Exception):
    """Wikidata did not answer (network, busy): asked again next time."""


def original_language(http, imdb="", tmdb="", is_episode=False):
    """Code of the original language, or None (unknown, or several). Raises ``NotReached``."""
    query = _query(imdb, tmdb, is_episode)
    if not query:
        return None
    try:
        resp = http.get(URL, params={"query": query, "format": "json"},
                        headers={"Accept": "application/sparql-results+json", "User-Agent": WIKIMEDIA_AGENT})
    except NetworkError as err:
        raise NotReached(str(err))
    if resp.status != 200:
        raise NotReached("HTTP %d" % resp.status)
    try:
        rows = json.loads(resp.body.decode("utf-8"))["results"]["bindings"]
        codes = []
        for row in rows:
            code = languages.normalize(row["code"]["value"])
            if code and code not in codes:
                codes.append(code)
    except (ValueError, KeyError, TypeError, AttributeError):
        raise NotReached("unreadable answer")
    if len(codes) != 1:  # none, or a work in several languages: which one is heard is not known
        log.info("Wikidata: original language of %s: %s", imdb or tmdb, codes or "unknown")
        return None
    return codes[0]
