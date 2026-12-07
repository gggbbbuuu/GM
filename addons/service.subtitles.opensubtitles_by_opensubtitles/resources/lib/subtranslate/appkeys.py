# -*- coding: utf-8 -*-
"""Keys of OpenSubtitles.com used by the add-on (users are not asked for one).

Each key goes with the User-Agent of its application: they are always sent together. The key in use first is the
pair of service.subtitles.opensubtitles_by_opensubtitles 5.3.12 (see the end of this file).
"""

# Fallback keys of OpenSubtitles.com (taken from service.subtitles.opensubtitles_by_opensubtitles): when the
# key in use reaches its daily download limit, the next one is tried. Each entry has its own User-Agent.
# Stored reversed and base64-encoded, as in that add-on (the "==" padding is cut off).
_OPENSUBTITLES_FALLBACK_RAW = [
    ("z4CMuEjdg4WanVHbwBSak92Sg02bj5yclxGdpRnY1NnblB3T", "YDaQ9mYhpmVipVM1h1VplkdYNnSIl0dYBVMzF1dy8Wc"),
    ("AjLw4CMukTMgMXZsRXa0JWdT5WZw9ULul2Z1xGUt4WamlHbsVmS", "QFbEV2QENGUWZkROlEMNR1blNXetBlMnF0bHdFTDV1Z"),
    ("AjLyEjLzIjdgIXZ5FGbQ10U", "00dmNDNRNnZSpkSvh1NYJncJZTdKtUduRlWzU0YYRma"),
    ("zV3bpJXYmVmb", "gVcMx0NWRjTmVERR5GetdzM1YUbWZme5wUSS1ET3cET"),
    ("UnQvt0R", "klRBV3QPFHMiV0R2l0aHFUUrZWbqdFWRFEMOlXMwJWV"),
]
_OPENSUBTITLES_FALLBACK_SHUFFLED = [  # tried after the ones above, in a random order (once per start)
    ("wclxGdpRnY1NnblB3T", "gHOilUTBJGV6lUSQZje3MjZTlnNGBVSRxERn52MNVGW"),
    ("wclxGdpRnY1NnblB3T", "cHVlJDVKhEc6JTNstUSrNEOshnR4V3ZZZ1QaNTWs9ma"),
    ("wclxGdpRnY1NnblB3T", "ITRE10N1E3doRVNtRXSYhkWsF2YS9GTolUctREbaNUN"),
    ("wclxGdpRnY1NnblB3T", "YmQFNzZhFDUt12btFTOPt2czdjTBdmQ3EFS1IUT6JHT"),
]


def _decode(text):
    import base64

    return base64.b64decode(text[::-1] + "==").decode("utf-8")


def _build_fallback():
    import random

    extra = list(_OPENSUBTITLES_FALLBACK_SHUFFLED)
    random.shuffle(extra)
    keys = []
    for agent, key in _OPENSUBTITLES_FALLBACK_RAW + extra:
        try:
            keys.append((_decode(agent), _decode(key)))
        except Exception:  # a damaged entry is skipped, never fatal
            continue
    return keys


# ``[(user_agent, api_key), ...]``
OPENSUBTITLES_FALLBACK = _build_fallback()


# The pair used first (search, login, download), as in service.subtitles.opensubtitles_by_opensubtitles 5.3.12:
# its default key, with the User-Agent that add-on sends with it. The same key listed above is not tried twice.
OPENSUBTITLES = _decode(_OPENSUBTITLES_FALLBACK_RAW[0][1])
OPENSUBTITLES_AGENT = "Opensubtitles.com Kodi plugin v1.0.7"
