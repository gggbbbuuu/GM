# -*- coding: utf-8 -*-
"""Experimental variant (feature/lektor): "SubTranslate VoiceOver", a copy of SubTranslate with its own id
(scripts/build_variant.py), installed from the experimental repository. Both would translate the same video
and fight over the subtitles: the variant does nothing while SubTranslate is enabled."""
import xbmc

from . import ADDON_ID, MAIN_ADDON_ID

BLOCKED_MESSAGE = 33523


def is_variant():
    return ADDON_ID != MAIN_ADDON_ID


def blocked():
    """True in the variant while SubTranslate itself is enabled."""
    if not is_variant():
        return False
    try:
        return bool(xbmc.getCondVisibility("System.AddonIsEnabled(%s)" % MAIN_ADDON_ID))
    except Exception:  # noqa: BLE001 - never stop the add-on for this check
        return False


def warn():
    from .common import notify, tr

    try:
        notify(tr(BLOCKED_MESSAGE), error=True, time_ms=10000)
    except Exception:  # noqa: BLE001
        xbmc.log("[%s] %s" % (ADDON_ID, "SubTranslate is enabled: the variant stays idle"), xbmc.LOGWARNING)
