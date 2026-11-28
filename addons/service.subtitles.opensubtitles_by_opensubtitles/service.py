# -*- coding: utf-8 -*-
"""SubTranslate - background service (progressive and automatic translation)."""
import os
import sys

import xbmc
import xbmcvfs

sys.path.insert(0, os.path.join(xbmcvfs.translatePath(os.path.dirname(os.path.abspath(__file__))), "resources", "lib"))


def _load():
    """The service, once Kodi knows the add-on again. During an update, Kodi may start the new service
    before it has registered the new version: reading the add-on then fails with "Unknown addon id"
    (seen on Kodi 22, 0.35.0). Wait for it a little instead of showing an error."""
    monitor = xbmc.Monitor()
    for _ in range(30):
        try:
            from subtranslate.kodi.service import run
            return run
        except RuntimeError as err:
            if "Unknown addon id" not in str(err):
                raise
            for name in [n for n in sys.modules if n == "subtranslate" or n.startswith("subtranslate.")]:
                del sys.modules[name]  # half-imported: imported again on the next try
            if monitor.waitForAbort(1):
                return None
    xbmc.log("Opensubtitles and more: add-on not registered after 30 s, service not started", xbmc.LOGWARNING)
    return None


_run = _load()
if _run is not None:
    _run()
