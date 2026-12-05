"""Anime-Skip API client — community anime skip timestamps via GraphQL.

API: https://api.anime-skip.com/graphql
Uses a permanent client ID (shared with Otaku community).
Uses AniList ID for lookups.
Provides typed timestamps: Intro, Credits, Canon, Preview, Branding, etc.
"""

import requests

from resources.lib.modules.globals import g

ANIME_SKIP_URL = "https://api.anime-skip.com/graphql"
ANIME_SKIP_CLIENT_ID = "buT57NJMu4G65vxGJWdj4UXgnq65Agfi"

ANIME_SKIP_HEADERS = {
    "X-Client-ID": ANIME_SKIP_CLIENT_ID,
    "Content-Type": "application/json",
    "User-Agent": "Seren",
}


def _whole(value):
    """The value as a whole number, or None (Anime-Skip has "13.5" specials, nulls and text)."""
    try:
        number = float(str(value))
    except (TypeError, ValueError):
        return None
    return int(number) if number.is_integer() else None


def get_episode_ids(anilist_id, episode_number, first_entry=False):
    """Find Anime-Skip episode IDs for an anime episode, best candidate first.

    Args:
        anilist_id: AniList ID (string or int)
        episode_number: Episode number (int)
        first_entry: True when the episode is in the show's first entry, TV season 1, with the same number inside it.
            Only then are Anime-Skip's season "1" rows preferred, rows listed by absolute number alone accepted
            (a show there can hold a whole franchise) and rows of other seasons dropped.

    Returns:
        list of Anime-Skip episode ID strings, or empty list
    """
    wanted = _whole(episode_number)
    if not anilist_id or not wanted:
        return []

    query = """
    query($service: ExternalService!, $serviceId: String!) {
        findShowsByExternalId(service: $service, serviceId: $serviceId) {
            episodes {
                id
                number
                absoluteNumber
                season
            }
        }
    }
    """
    variables = {"service": "ANILIST", "serviceId": str(anilist_id)}

    try:
        response = requests.post(
            ANIME_SKIP_URL,
            headers=ANIME_SKIP_HEADERS,
            json={"query": query, "variables": variables},
            timeout=5,
        )
        if not response.ok:
            return []

        data = response.json()
        shows = data.get("data", {}).get("findShowsByExternalId", [])
        episodes = [ep for show in shows for ep in show.get("episodes", [])]

        numbered = [ep for ep in episodes if _whole(ep.get("number")) == wanted]
        if first_entry:
            # A season 1 row whose absolute number says otherwise is really another season's episode: tried last
            first = sorted(
                (ep for ep in numbered if str(ep.get("season")) == "1"),
                key=lambda ep: _whole(ep.get("absoluteNumber")) not in (None, wanted),
            )
            absolute = [
                ep for ep in episodes
                if ep.get("number") in (None, "")
                and str(ep.get("season")) == "1"
                and _whole(ep.get("absoluteNumber")) == wanted
            ]
            numbered = first + absolute or [ep for ep in numbered if ep.get("season") in (None, "")]
        return [ep["id"] for ep in numbered]

    except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as e:
        g.log(f"Anime-Skip episode lookup error (AniList={anilist_id}, ep={episode_number}): {e}", "warning")
        return []


def get_timestamps(episode_ids):
    """Fetch typed timestamps for Anime-Skip episode IDs.

    Args:
        episode_ids: list of Anime-Skip episode ID strings

    Returns:
        list of timestamp dicts: [{'at': float, 'type': {'name': str}}, ...]
        or empty list
    """
    if not episode_ids:
        return []

    query = """
    query($episodeId: ID!) {
        findTimestampsByEpisodeId(episodeId: $episodeId) {
            at
            type {
                name
            }
        }
    }
    """

    for ep_id in episode_ids:
        try:
            response = requests.post(
                ANIME_SKIP_URL,
                headers=ANIME_SKIP_HEADERS,
                json={"query": query, "variables": {"episodeId": ep_id}},
                timeout=5,
            )
            if not response.ok:
                continue

            data = response.json()
            timestamps = data.get("data", {}).get("findTimestampsByEpisodeId", [])
            if timestamps:
                return timestamps

        except (requests.RequestException, ValueError, KeyError) as e:
            g.log(f"Anime-Skip timestamp error (ep_id={ep_id}): {e}", "warning")
            continue

    return []


def _parse(timestamps):
    """Typed timestamps -> {"intro": {...}, "outro": {...}} (only what is complete), or None."""
    result = {}
    intro_start = None
    intro_end = None
    outro_start = None
    outro_end = None

    # A real "Intro" marker wins over "Branding" (a studio logo, often at 0:00); it ends where the next marker begins
    ordered = sorted((ts for ts in timestamps if ts.get("at") is not None), key=lambda ts: ts["at"])
    real_intro = any(ts.get("type", {}).get("name") in ("Intro", "New Intro") for ts in ordered)
    intro_names = ("Intro", "New Intro") if real_intro else ("Branding",)

    for ts in ordered:
        ts_type = ts.get("type", {}).get("name", "")
        ts_at = ts.get("at")
        if ts_at is None:
            continue

        # Intro detection
        if intro_start is None and ts_type in intro_names:
            intro_start = int(ts_at)
        elif intro_start is not None and intro_end is None and (real_intro or ts_type == "Canon") and int(ts_at) > intro_start:
            intro_end = int(ts_at)

        # Outro detection
        if outro_start is None and ts_type in ("Credits", "New Credits", "Mixed Credits"):
            outro_start = int(ts_at)
        elif outro_start is not None and outro_end is None and ts_type in ("Canon", "Preview"):
            outro_end = int(ts_at)

    if intro_start is not None and intro_end is not None:
        result["intro"] = {"start": intro_start, "end": intro_end}
    if outro_start is not None and outro_end is not None:
        result["outro"] = {"start": outro_start, "end": outro_end}

    return result if result else None


def get_skip_times(anilist_id, episode_number, first_entry=False):
    """Get intro and outro skip times from Anime-Skip.

    The candidates of get_episode_ids are tried in order (at most 4) until one gives a complete intro or outro.

    Args:
        anilist_id: AniList ID (string or int)
        episode_number: Episode number (int)
        first_entry: see get_episode_ids

    Returns:
        dict with optional 'intro' and 'outro' keys, each containing
        {'start': int, 'end': int} in seconds. Returns None if no data.
    """
    for episode_id in get_episode_ids(anilist_id, episode_number, first_entry)[:4]:
        result = _parse(get_timestamps([episode_id]))
        if result:
            return result
    return None
