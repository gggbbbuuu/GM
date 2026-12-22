# -*- coding: utf-8 -*-
"""
«Σημαίες» στο Kodi (ιδιότητες του αρχικού παραθύρου), κοινές για όλες τις εκτελέσεις της υπηρεσίας,
ακόμη κι όταν στο μεταξύ έχουν αντικατασταθεί τα αρχεία της.
    build  : τρέχει έλεγχος του build
    addons : τρέχει η παρακολούθηση ενημερώσεων προσθέτων
"""
import time

import xbmc
import xbmcgui

STALE = 900     # σημαία παλιότερη από τόσο αγνοείται (έμεινε από εκτέλεση που διακόπηκε απότομα)
MAX_WAIT = 600


def _key(name):
    return 'service.gkobu.updater.%s' % name


def acquire(name):
    xbmcgui.Window(10000).setProperty(_key(name), str(int(time.time())))


def release(name):
    xbmcgui.Window(10000).clearProperty(_key(name))


def is_busy(name):
    since = xbmcgui.Window(10000).getProperty(_key(name))
    return since.isdigit() and time.time() - int(since) < STALE


def wait_free(*names):
    """Περιμένει να κατέβουν οι σημαίες. False αν κλείνει το Kodi."""
    monitor = xbmc.Monitor()
    start = time.time()
    while any(is_busy(name) for name in names) and time.time() - start < MAX_WAIT:
        if monitor.waitForAbort(1):
            return False
    return True
