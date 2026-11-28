# -*- coding: utf-8 -*-
"""SubTranslate - actions launched from the settings dialog (RunScript)."""
import os
import sys

import xbmcvfs

sys.path.insert(0, os.path.join(xbmcvfs.translatePath(os.path.dirname(os.path.abspath(__file__))), "resources", "lib"))

from subtranslate.kodi.tools import run  # noqa: E402

run(sys.argv)
