"""AniSkip API client — community-maintained anime intro/outro skip timestamps.

API docs: https://api.aniskip.com/api-docs
Endpoint: GET /v2/skip-times/{mal_id}/{episode_number}?types=op&types=ed&types=mixed-op&types=mixed-ed&types=recap&episodeLength=0
No auth required. One request asks for every type Seren uses.
"""

import requests

from resources.lib.modules.globals import g

ANISKIP_BASE_URL = "https://api.aniskip.com/v2/skip-times"

# AniSkip skip type -> Seren segment type. A dedicated type (op / ed) wins over its "mixed" variant.
SKIP_TYPE_MAP = {"op": "intro", "mixed-op": "intro", "ed": "credits", "mixed-ed": "credits", "recap": "recap"}
REQUEST_TYPES = ("op", "ed", "mixed-op", "mixed-ed", "recap")


def _request(mal_id, episode_number):
    """AniSkip's answer for every type in REQUEST_TYPES, or None (nothing found, a 404 {"found": false}, or failure)."""
    try:
        url = f"{ANISKIP_BASE_URL}/{mal_id}/{int(episode_number)}"
        params = [("types", skip_type) for skip_type in REQUEST_TYPES] + [("episodeLength", 0)]
        response = requests.get(url, params=params, timeout=5, headers={"User-Agent": "Seren"})
        if not response.ok:
            return None
        data = response.json()
        if data.get("found") and data.get("results"):
            return data
        return None
    except requests.RequestException as e:
        g.log(f"AniSkip API error (MAL={mal_id}, ep={episode_number}): {e}", "warning")
        return None
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        g.log(f"AniSkip parse error: {e}", "warning")
        return None


def get_segments(mal_id, episode_number):
    """Skip times of an episode as {"intro": (start, end), "credits": (start, end), "recap": (start, end)} in whole
    seconds, only the types found ({} when none). Per type a dedicated result (op / ed) wins over a mixed one
    (mixed-op / mixed-ed); between two of the same kind the longer interval wins."""
    if not mal_id or not episode_number:
        return {}
    data = _request(mal_id, episode_number)
    if not data:
        return {}

    best = {}  # seg_type -> (mixed, start, end)
    for entry in data.get("results") or []:
        if not isinstance(entry, dict):
            continue
        skip_type = str(entry.get("skipType") or "")
        seg_type = SKIP_TYPE_MAP.get(skip_type)
        if not seg_type:
            continue
        try:
            start = float(entry["interval"]["startTime"])
            end = float(entry["interval"]["endTime"])
        except (KeyError, TypeError, ValueError):
            continue
        if start < 0 or end <= start:
            continue
        mixed = skip_type.startswith("mixed")
        current = best.get(seg_type)
        if (
            current is None
            or (current[0] and not mixed)
            or (current[0] == mixed and end - start > current[2] - current[1])
        ):
            best[seg_type] = (mixed, start, end)

    return {k: (int(v[1]), int(v[2])) for k, v in best.items() if int(v[2]) > int(v[1])}
